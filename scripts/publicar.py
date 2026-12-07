"""Publica no Instagram do Plotoon (@plotoon.app) os posts aprovados da pasta posts/.

Cada post é uma pasta em posts/ com:
  - 1.jpg (e 2.jpg, 3.jpg... vira carrossel), ou video.mp4 (vira Reel, também no feed)
  - post.json: {"titulo", "legenda", "aprovado": true/false, "quando": "2026-11-27T12:00:00-03:00" ou null,
                "capa_ms": 1500 (só Reel, opcional: o segundo do vídeo que vira capa, em milissegundos)}
Quando publica, grava publicado.json na pasta e não mexe mais nela.

Modos:
  python scripts/publicar.py            -> publica o que estiver aprovado e no horário
  python scripts/publicar.py verificar  -> só confere se a chave funciona (não publica nada)
  python scripts/publicar.py comentarios -> conta comentários dos posts e quantos pediram cada palavra (ZAP, AGENTE, IA...)
                                            (só números: o repositório é público, então não mostra nome nem texto de ninguém)
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

VERSAO = "v25.0"
GRAPH = f"https://graph.facebook.com/{VERSAO}"
PAGINA = os.environ.get("IG_PAGE_ID", "1507688999086201")  # Página do Facebook "Plotoon" (a da Vulka vem pelo workflow vulka.yml)
RAIZ = Path(__file__).resolve().parent.parent
POSTS = RAIZ / os.environ.get("IG_POSTS_DIR", "posts")  # fila do perfil: posts/ (Plotoon) ou posts-vulka/ (Vulka Business)
LIMITE_POR_RODADA = 3


def token():
    t = os.environ.get("IG_TOKEN", "").strip()
    if not t:
        sys.exit("Falta o segredo IG_TOKEN no repositório (Settings > Secrets and variables > Actions).")
    return t


def graph(caminho, params=None, metodo="GET"):
    params = dict(params or {})
    params["access_token"] = token()
    dados = urllib.parse.urlencode(params).encode()
    if metodo == "GET":
        req = urllib.request.Request(f"{GRAPH}{caminho}?{dados.decode()}")
    else:
        req = urllib.request.Request(f"{GRAPH}{caminho}", data=dados, method=metodo)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        corpo = e.read().decode(errors="replace")
        try:
            msg = json.loads(corpo)["error"]["message"]
        except Exception:
            msg = corpo[:300]
        raise RuntimeError(f"Meta respondeu {e.code}: {msg}") from None


def conta_instagram():
    p = graph(f"/{PAGINA}", {"fields": "instagram_business_account"})
    ig = (p.get("instagram_business_account") or {}).get("id")
    if not ig:
        raise RuntimeError(f"A Página {PAGINA} não tem conta do Instagram ligada (ou a chave não enxerga essa Página).")
    return ig


def esperar_pronto(container):
    for _ in range(30):
        s = graph(f"/{container}", {"fields": "status_code"}).get("status_code")
        if s == "FINISHED":
            return
        if s in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"A Meta recusou a mídia ({s}).")
        time.sleep(3)
    raise RuntimeError("A Meta demorou demais pra processar a imagem.")


def url_publica(arquivo):
    repo = os.environ["GITHUB_REPOSITORY"]
    sha = os.environ.get("GITHUB_SHA", "main")
    rel = arquivo.relative_to(RAIZ).as_posix()
    return f"https://raw.githubusercontent.com/{repo}/{sha}/{urllib.parse.quote(rel)}"


def chave_legenda(t):
    linha = (t or "").strip().split("\n")[0]
    return re.sub(r"[^a-z0-9]+", " ", unicodedata.normalize("NFD", linha).encode("ascii", "ignore").decode().lower()).strip()


def ja_postado(ig, legenda):
    """O Instagram é a fonte da verdade: se um post recente tem a mesma 1ª linha de legenda, ele já saiu
    (uma rodada que começa logo depois da outra pode não ver o publicado.json recém-gravado)."""
    alvo = chave_legenda(legenda)
    if len(alvo) < 12:
        return None
    try:
        midias = graph(f"/{ig}/media", {"fields": "id,caption,permalink,timestamp", "limit": "12"}).get("data", [])
    except RuntimeError:
        return None
    return next((m for m in midias if chave_legenda(m.get("caption")) == alvo), None)


def enviar_video(container, video):
    """Envio resumível: o arquivo vai direto pra Meta, sem precisar de link público."""
    req = urllib.request.Request(
        f"https://rupload.facebook.com/ig-api-upload/{VERSAO}/{container}",
        data=video.read_bytes(),
        method="POST",
        headers={"Authorization": f"OAuth {token()}", "offset": "0", "file_size": str(video.stat().st_size)},
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Envio do vídeo recusado ({e.code}): {e.read().decode(errors='replace')[:300]}") from None


def padrao_meta(video):
    """Recomprime no formato que a Meta mais aceita (H.264 High 4.1, 30 fps, quadro-chave a cada 2 s, AAC 48 kHz)."""
    if not shutil.which("ffmpeg"):
        subprocess.run("sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg", shell=True, check=True)
    saida = Path(tempfile.mkdtemp()) / "reel_meta.mp4"  # fora de posts/: não vai pro repositório
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.1",
                    "-pix_fmt", "yuv420p", "-r", "30", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0", "-b:v", "5M",
                    "-maxrate", "6M", "-bufsize", "10M", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                    "-movflags", "+faststart", str(saida)], check=True)
    return saida


def publicar_reel(ig, info, video):
    """A Meta às vezes recusa vídeo mais longo de forma intermitente (o mesmo arquivo passa na tentativa seguinte):
    tenta 3 vezes com o original e, se não for, 2 vezes recomprimido. Container não publicado some sozinho em 24 h."""
    erros = []
    video_original = video
    fases = () if info.get("via_link") else (("original", 3), ("padrão Meta", 2))  # via_link: pula o envio do arquivo
    for fase, vezes in fases:
        if fase == "padrão Meta":
            video = padrao_meta(video)
        for n in range(vezes):
            print(f"  Reel ({video.stat().st_size / 1e6:.1f} MB, {fase}), tentativa {n + 1}/{vezes}")
            criacao = graph(f"/{ig}/media", {"media_type": "REELS", "upload_type": "resumable", "caption": info.get("legenda", ""),
                                              "share_to_feed": "true", "thumb_offset": str(int(info.get("capa_ms", 1500)))}, "POST")["id"]
            try:
                enviar_video(criacao, video)
            except RuntimeError as e:
                erros.append(str(e)[:120])
                print(f"  {e}")
                time.sleep(45)
                continue
            situacao = None
            for _ in range(40):  # até 10 minutos processando
                situacao = graph(f"/{criacao}", {"fields": "status_code,status"})
                if situacao.get("status_code") in ("FINISHED", "ERROR", "EXPIRED"):
                    break
                time.sleep(15)
            if (situacao or {}).get("status_code") == "FINISHED":
                return criacao
            erros.append(f"processamento: {situacao}"[:160])
            print(f"  a Meta não processou: {situacao}")
            time.sleep(45)
    # último caminho: a Meta baixa o vídeo do link público do repositório (em vez de receber o arquivo)
    for n in range(2):
        print(f"  Reel pelo link público, tentativa {n + 1}/2")
        try:
            criacao = graph(f"/{ig}/media", {"media_type": "REELS", "video_url": url_publica(video_original), "caption": info.get("legenda", ""),
                                              "share_to_feed": "true", "thumb_offset": str(int(info.get("capa_ms", 1500)))}, "POST")["id"]
        except RuntimeError as e:
            erros.append(str(e)[:120]); print(f"  {e}"); time.sleep(30); continue
        situacao = None
        for _ in range(40):
            situacao = graph(f"/{criacao}", {"fields": "status_code,status"})
            if situacao.get("status_code") in ("FINISHED", "ERROR", "EXPIRED"):
                break
            time.sleep(15)
        if (situacao or {}).get("status_code") == "FINISHED":
            return criacao
        erros.append(f"link: {situacao}"[:200]); print(f"  a Meta não processou pelo link: {situacao}")
        time.sleep(30)
    raise RuntimeError("A Meta recusou o Reel em todas as tentativas: " + " | ".join(erros[-3:]))


def publicar_post(ig, pasta, info):
    video = pasta / "video.mp4"
    if video.exists():
        criacao = publicar_reel(ig, info, video)
        media = graph(f"/{ig}/media_publish", {"creation_id": criacao}, "POST")["id"]
        try:
            link = graph(f"/{media}", {"fields": "permalink"}).get("permalink")
        except RuntimeError:
            link = None
        return media, link
    imagens = sorted(pasta.glob("*.jpg"), key=lambda p: int(p.stem) if p.stem.isdigit() else 999)
    if not imagens:
        raise RuntimeError("Pasta sem imagem .jpg")
    legenda = info.get("legenda", "")
    if len(imagens) == 1:
        criacao = graph(f"/{ig}/media", {"image_url": url_publica(imagens[0]), "caption": legenda}, "POST")["id"]
    else:
        filhos = []
        for img in imagens[:10]:
            filho = graph(f"/{ig}/media", {"image_url": url_publica(img), "is_carousel_item": "true"}, "POST")["id"]
            esperar_pronto(filho)
            filhos.append(filho)
        criacao = graph(f"/{ig}/media", {"media_type": "CAROUSEL", "children": ",".join(filhos), "caption": legenda}, "POST")["id"]
    esperar_pronto(criacao)
    media = graph(f"/{ig}/media_publish", {"creation_id": criacao}, "POST")["id"]
    try:
        link = graph(f"/{media}", {"fields": "permalink"}).get("permalink")
    except RuntimeError:
        link = None
    return media, link


def na_hora(info, agora):
    if not info.get("aprovado"):
        return False
    quando = info.get("quando")
    if not quando:
        return True
    return datetime.fromisoformat(quando) <= agora


def main():
    ig = conta_instagram()
    if len(sys.argv) > 1 and sys.argv[1] == "verificar":
        c = graph(f"/{ig}", {"fields": "username,followers_count,media_count"})
        print(f"Chave OK: @{c.get('username')} · {c.get('media_count')} posts · {c.get('followers_count')} seguidores")
        return
    if len(sys.argv) > 1 and sys.argv[1] == "comentarios":
        palavras = ["ZAP", "MENTOR", "INSTA", "ANUNCIO", "EU QUERO", "AGENTE", "IA"]
        limpa = lambda t: unicodedata.normalize("NFD", t or "").encode("ascii", "ignore").decode().upper()
        midias = graph(f"/{ig}/media", {"fields": "id,caption,timestamp,comments_count,like_count", "limit": "20"}).get("data", [])
        total = {k: 0 for k in palavras}
        sem_resposta = 0
        for m in midias:
            linha = f"{m.get('timestamp', '')[:16]} | {limpa(m.get('caption'))[:38]:38} | {m.get('comments_count', 0):>3} coment. | {m.get('like_count', 0):>3} curt."
            if m.get("comments_count"):
                try:
                    cs = graph(f"/{m['id']}/comments", {"fields": "text,replies{id}", "limit": "100"}).get("data", [])
                except RuntimeError as e:
                    print(linha, "| sem acesso aos comentários:", str(e)[:80])
                    continue
                achou = {}
                for c in cs:
                    t = limpa(c.get("text"))
                    for k in palavras:
                        if re.search(rf"\b{k}S?\b", t):
                            achou[k] = achou.get(k, 0) + 1
                            total[k] += 1
                            if not (c.get("replies") or {}).get("data"):
                                sem_resposta += 1
                            break
                if achou:
                    linha += " | " + ", ".join(f"{k}: {n}" for k, n in achou.items())
            print(linha)
        print("Pediram pela palavra:", ", ".join(f"{k}: {n}" for k, n in total.items()), f"| sem resposta: {sem_resposta}")
        return
    if len(sys.argv) > 1 and sys.argv[1] == "testar":
        # prepara cada imagem na Meta sem publicar (o rascunho some sozinho em 24h)
        for pasta in sorted(p for p in POSTS.iterdir() if p.is_dir()):
            imgs = sorted(pasta.glob("*.jpg"))
            if not imgs or (pasta / "video.mp4").exists():
                continue  # Reel: o teste seria mandar o vídeo inteiro; ele é conferido na hora de publicar
            img = imgs[0]
            c = graph(f"/{ig}/media", {"image_url": url_publica(img), "caption": "teste"}, "POST")["id"]
            esperar_pronto(c)
            print(f"  {pasta.name}: imagem aceita pela Meta (nada publicado)")
        return
    agora = datetime.now(timezone.utc)
    feitos = 0
    for pasta in sorted(p for p in POSTS.iterdir() if p.is_dir()):
        if (pasta / "publicado.json").exists():
            continue
        info = json.loads((pasta / "post.json").read_text(encoding="utf-8"))
        if not na_hora(info, agora):
            continue
        if feitos >= LIMITE_POR_RODADA:
            break
        print(f"Publicando {pasta.name}…")
        ja = ja_postado(ig, info.get("legenda", ""))
        if ja:
            (pasta / "publicado.json").write_text(json.dumps({"media_id": ja["id"], "permalink": ja.get("permalink"), "em": ja.get("timestamp"), "ja_estava_no_perfil": True}, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  já estava no perfil: {ja.get('permalink')} (só registrei)")
            continue
        try:
            media, link = publicar_post(ig, pasta, info)
        except RuntimeError as e:
            print(f"  erro: {e}")
            (pasta / "erro.json").write_text(json.dumps({"erro": str(e), "em": agora.isoformat()}, ensure_ascii=False, indent=2), encoding="utf-8")
            break
        (pasta / "erro.json").unlink(missing_ok=True)
        (pasta / "publicado.json").write_text(json.dumps({"media_id": media, "permalink": link, "em": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  publicado: {link or media}")
        feitos += 1
        if (pasta / "video.mp4").exists():
            break  # no máximo 1 Reel por rodada
        time.sleep(20)
    print(f"{feitos} post(s) publicado(s) nesta rodada.")


if __name__ == "__main__":
    main()
