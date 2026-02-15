import os, re, uuid, tempfile, subprocess, threading, time
from pathlib import Path
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from minio import Minio

MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "minio.minio.svc.cluster.local:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "medialoader")
MINIO_SECURE = os.getenv("MINIO_SECURE", "false").lower() == "true"
MAX_SECONDS = int(os.getenv("MAX_SECONDS", "300"))
TTL_SECONDS = int(os.getenv("TTL_SECONDS", "300"))

app = FastAPI(title="MediaLoader")
minio = Minio(MINIO_ENDPOINT, access_key=MINIO_ACCESS_KEY, secret_key=MINIO_SECRET_KEY, secure=MINIO_SECURE)

def ensure_bucket():
    if not minio.bucket_exists(MINIO_BUCKET):
        minio.make_bucket(MINIO_BUCKET)

def cleanup_later(obj_name: str, ttl: int):
    def _run():
        time.sleep(ttl)
        try:
            minio.remove_object(MINIO_BUCKET, obj_name)
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()

def video_duration(url: str) -> int:
    p = subprocess.run(["yt-dlp", "--js-runtimes", "node", "--dump-json", "--no-playlist", url], capture_output=True, text=True)
    if p.returncode != 0:
        raise HTTPException(400, f"Não foi possível ler metadados: {p.stderr[:300]}")
    m = re.search(r'"duration"\s*:\s*(\d+)', p.stdout)
    if not m:
        raise HTTPException(400, "Não foi possível identificar duração do vídeo")
    return int(m.group(1))

@app.get("/", response_class=HTMLResponse)
def home():
    return """<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>Download de Videos</title>
<style>
:root{--bg:#070d1f;--card:#101936;--line:#24335f;--text:#eaf0ff;--muted:#9fb0d8;--accent:#5d84ff;--accent2:#6f93ff}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:radial-gradient(1100px 500px at 50% -10%,#1a2b58 0%,var(--bg) 55%);font-family:Inter,system-ui;color:var(--text)}
.card{width:min(760px,92vw);background:linear-gradient(180deg,#121d3f 0%, #0f1836 100%);border:1px solid var(--line);border-radius:18px;padding:28px;box-shadow:0 20px 60px #0008}
h1{margin:0 0 18px 0;text-align:center;font-size:34px;letter-spacing:.2px}
form{width:100%;max-width:680px;margin:0 auto}
label{display:block;text-align:left;color:var(--muted);font-size:13px;margin:8px 0 6px}
input,button{width:100%;padding:13px 14px;border-radius:12px;border:1px solid #30457d;background:#0b1430;color:#fff;outline:none}
input:focus{border-color:var(--accent);box-shadow:0 0 0 3px #4f7cff33}
.row{display:grid;grid-template-columns:1fr 1fr;gap:12px}
button{margin-top:14px;background:linear-gradient(180deg,var(--accent2),var(--accent));border:none;font-weight:800;cursor:pointer}
.hint{text-align:center;color:var(--muted);font-size:12px;margin-top:10px}
@media (max-width:640px){.row{grid-template-columns:1fr}}
</style></head><body>
<div class='card'>
<h1>Download de Videos</h1>
<form action='/download' method='post'>
<label>URI do video</label>
<input name='url' placeholder='https://...' required />
<div class='row'>
  <div>
    <label>Início (s)</label>
    <input name='start_time' type='number' min='0' value='0' />
  </div>
  <div>
    <label>Fim (s)</label>
    <input name='end_time' type='number' min='0' placeholder='vazio = duração total' />
  </div>
</div>
<button type='submit'>Download</button>
<div class='hint'>Máximo 5min • Link expira em 5min</div>
</form>
</div></body></html>"""


@app.post("/download")
def download(url: str = Form(...), start_time: int = Form(0), end_time: str = Form("")):
    ensure_bucket()
    if start_time < 0:
        raise HTTPException(400, "start_time inválido")
    total = video_duration(url)
    end = total if str(end_time).strip() == "" else int(end_time)
    if end <= start_time:
        raise HTTPException(400, "end_time deve ser maior que start_time")
    warning = None
    if (end - start_time) > MAX_SECONDS:
        end = start_time + MAX_SECONDS
        warning = f"Aviso: conteúdo maior que {MAX_SECONDS//60}min. O download foi limitado aos primeiros {MAX_SECONDS//60}min do trecho solicitado."

    with tempfile.TemporaryDirectory() as td:
        outtmpl = str(Path(td) / "%(title).80s-%(id)s.%(ext)s")
        section = f"*{start_time}-{end}"
        p = subprocess.run([
            "yt-dlp","--js-runtimes","node","--no-playlist","--download-sections",section,
            "-f","bv*+ba/b","--merge-output-format","mp4","-o",outtmpl,url
        ], capture_output=True, text=True)
        if p.returncode != 0:
            raise HTTPException(400, f"Falha no download: {p.stderr[-400:]}")
        files = list(Path(td).glob("*"))
        if not files:
            raise HTTPException(500, "Arquivo não gerado")
        fp = max(files, key=lambda x: x.stat().st_size)
        obj = f"downloads/{uuid.uuid4()}-{fp.name}"
        minio.fput_object(MINIO_BUCKET, obj, str(fp), content_type="video/mp4")
        urlp = minio.presigned_get_object(MINIO_BUCKET, obj, expires=TTL_SECONDS)
        cleanup_later(obj, TTL_SECONDS)
        if warning:
            return HTMLResponse(f"<html><body style='font-family:system-ui;background:#0b1020;color:#e8ecff;padding:24px'><h3>{warning}</h3><p><a style='color:#8fb3ff' href='{urlp}'>Clique aqui para baixar agora</a></p></body></html>")
        return RedirectResponse(url=urlp, status_code=302)
