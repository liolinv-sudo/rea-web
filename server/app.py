#!/usr/bin/env python3
"""rea-web: liten webbserver runt rea-video (endast Pythons standardbibliotek).

Flöde: ladda upp en video (eller ange en länk) -> jobbet köas -> `rea-video decompose`
körs -> rapporten (report.html) serveras under /jobs/<id>/report/.

Miljövariabler (alla valfria):
  REA_VIDEO_CMD     kommando för rea-video, t.ex. "rea-video" (standard) eller "python -m rea_video.cli"
  REA_ENV_FILE      .env med VLM-konfiguration (skickas som --env-file)
  REA_USE_VLM       "1" för att lägga till --vlm
  REA_WEB_DATA      datamapp (standard ./data)
  REA_WEB_HOST      standard 127.0.0.1
  REA_WEB_PORT      standard 8000
  REA_WEB_TOKEN     om satt krävs inloggning med denna kod (rekommenderas om servern nås utifrån)
  REA_MAX_UPLOAD_MB största uppladdning, standard 500
  REA_JOB_TIMEOUT   sekunder per jobb, standard 3600
  REA_WORKERS       antal samtidiga jobb, standard 1
"""
from __future__ import annotations

import hmac
import http.cookies
import json
import mimetypes
import os
import queue
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
LANGS = {"en", "zh"}
JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")


class Config:
    def __init__(self) -> None:
        self.cmd = shlex.split(os.environ.get("REA_VIDEO_CMD", "rea-video"))
        self.env_file = os.environ.get("REA_ENV_FILE") or None
        self.use_vlm = os.environ.get("REA_USE_VLM") == "1"
        self.data = Path(os.environ.get("REA_WEB_DATA", ROOT / "data")).resolve()
        self.host = os.environ.get("REA_WEB_HOST", "127.0.0.1")
        self.port = int(os.environ.get("REA_WEB_PORT", "8000"))
        self.token = os.environ.get("REA_WEB_TOKEN") or None
        self.max_upload = int(float(os.environ.get("REA_MAX_UPLOAD_MB", "500")) * 1024 * 1024)
        self.timeout = int(os.environ.get("REA_JOB_TIMEOUT", "3600"))
        self.workers = max(1, int(os.environ.get("REA_WORKERS", "1")))
        self.ytdlp = shutil.which("yt-dlp") is not None


CFG = Config()


# --------------------------------------------------------------------------- jobs
class Jobs:
    """Jobb lagras som data/jobs/<id>/job.json så att historiken överlever omstart."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.dir = cfg.data / "jobs"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.q: "queue.Queue[str]" = queue.Queue()
        self._load()
        for _ in range(cfg.workers):
            threading.Thread(target=self._worker, daemon=True).start()

    # -- lagring
    def _path(self, jid: str) -> Path:
        return self.dir / jid

    def _load(self) -> None:
        self.jobs: dict[str, dict] = {}
        for p in self.dir.glob("*/job.json"):
            try:
                job = json.loads(p.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if job.get("status") in {"queued", "downloading", "running"}:
                job["status"] = "error"
                job["error"] = "Servern startades om medan jobbet pågick."
                self._save(job)
            self.jobs[job["id"]] = job

    def _save(self, job: dict) -> None:
        tmp = self._path(job["id"]) / "job.json.tmp"
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(self._path(job["id"]) / "job.json")

    def update(self, jid: str, **kw) -> None:
        with self.lock:
            job = self.jobs[jid]
            job.update(kw)
            self._save(job)

    # -- API
    def create(self, *, title: str, lang: str, filename: str | None = None, url: str | None = None) -> dict:
        jid = uuid.uuid4().hex[:12]
        self._path(jid).mkdir(parents=True)
        job = {
            "id": jid, "title": title, "lang": lang, "filename": filename, "url": url,
            "status": "queued", "created": time.time(), "finished": None,
            "verdict": None, "shots": None, "duration": None, "error": None,
        }
        with self.lock:
            self.jobs[jid] = job
            self._save(job)
        return job

    def enqueue(self, jid: str) -> None:
        self.q.put(jid)

    def public(self, job: dict, with_log: bool = False) -> dict:
        d = {k: v for k, v in job.items() if k not in {"filename"}}
        d["report"] = f"/jobs/{job['id']}/report/report.html" if job["status"] == "done" else None
        if with_log:
            log = self._path(job["id"]) / "log.txt"
            try:
                d["log"] = log.read_text("utf-8", "replace")[-4000:]
            except OSError:
                d["log"] = ""
        return d

    def list(self) -> list[dict]:
        with self.lock:
            return [self.public(j) for j in sorted(self.jobs.values(), key=lambda j: -j["created"])]

    def get(self, jid: str) -> dict | None:
        with self.lock:
            return self.jobs.get(jid)

    def delete(self, jid: str) -> bool:
        with self.lock:
            job = self.jobs.get(jid)
            if not job or job["status"] in {"queued", "downloading", "running"}:
                return False
            del self.jobs[jid]
        shutil.rmtree(self._path(jid), ignore_errors=True)
        return True

    # -- arbetare
    def _worker(self) -> None:
        while True:
            jid = self.q.get()
            try:
                self._run(jid)
            except Exception as e:  # noqa: BLE001 - ett fel ska aldrig stoppa arbetaren
                self.update(jid, status="error", error=f"Internt fel: {e}", finished=time.time())

    def _run(self, jid: str) -> None:
        job = self.jobs[jid]
        jdir = self._path(jid)
        log = open(jdir / "log.txt", "ab", buffering=0)
        try:
            if job["url"]:
                self.update(jid, status="downloading")
                src = self._download(job["url"], jdir, log)
            else:
                src = jdir / job["filename"]
            self.update(jid, status="running")
            out = jdir / "out"
            argv = list(self.cfg.cmd)
            if self.cfg.env_file:
                argv += ["--env-file", self.cfg.env_file]
            argv += ["--lang", job["lang"], "decompose", str(src), "-o", str(out)]
            if self.cfg.use_vlm:
                argv.append("--vlm")
            log.write(("$ " + " ".join(shlex.quote(a) for a in argv) + "\n").encode())
            proc = subprocess.run(
                argv, stdout=subprocess.PIPE, stderr=log, timeout=self.cfg.timeout, check=False,
            )
            if proc.returncode != 0 or not (out / "report.html").exists():
                self.update(jid, status="error", finished=time.time(),
                            error=f"rea-video avslutade med kod {proc.returncode}. Se loggen.")
                return
            meta = self._parse_result(proc.stdout, out)
            self.update(jid, status="done", finished=time.time(), **meta)
        except subprocess.TimeoutExpired:
            self.update(jid, status="error", finished=time.time(), error=f"Tidsgräns ({self.cfg.timeout}s) överskreds.")
        except _DownloadError as e:
            self.update(jid, status="error", finished=time.time(), error=str(e))
        finally:
            log.close()
            # originalvideon behövs inte efter körning; spara plats
            for f in jdir.glob("input.*"):
                f.unlink(missing_ok=True)

    @staticmethod
    def _parse_result(stdout: bytes, out: Path) -> dict:
        meta: dict = {"verdict": None, "shots": None, "duration": None}
        try:
            res = json.loads(stdout.decode("utf-8", "replace"))
            meta["verdict"], meta["shots"] = res.get("verdict"), res.get("shots")
        except ValueError:
            pass
        try:
            summ = json.loads((out / "breakdown.json").read_text("utf-8")).get("summary", {})
            meta["verdict"] = meta["verdict"] or summ.get("verdict")
            meta["shots"] = meta["shots"] or summ.get("shots")
            meta["duration"] = summ.get("duration")
        except (OSError, ValueError):
            pass
        return meta

    def _download(self, url: str, jdir: Path, log) -> Path:
        argv = ["yt-dlp", "--no-playlist", "-f", "bv*[height<=720]+ba/b", "--merge-output-format", "mp4",
                "-o", str(jdir / "input.%(ext)s"), "--", url]
        log.write(("$ " + " ".join(shlex.quote(a) for a in argv) + "\n").encode())
        try:
            proc = subprocess.run(argv, stdout=log, stderr=log, timeout=self.cfg.timeout, check=False)
        except FileNotFoundError:
            raise _DownloadError("yt-dlp är inte installerat på servern.")
        files = sorted(jdir.glob("input.*"))
        if proc.returncode != 0 or not files:
            raise _DownloadError("Nedladdningen misslyckades (se loggen). Ladda upp filen direkt istället.")
        return files[0]


class _DownloadError(Exception):
    pass


# --------------------------------------------------------------------------- HTTP
def safe_filename(name: str) -> str | None:
    """Returnerar ett säkert filnamn (endast basnamn, känd videoändelse) eller None."""
    base = os.path.basename(name.replace("\\", "/")).strip()
    ext = Path(base).suffix.lower()
    if ext not in VIDEO_EXTS:
        return None
    stem = re.sub(r"[^\w.\- ]", "_", Path(base).stem, flags=re.UNICODE).strip(" .") or "video"
    return stem[:80] + ext


class Handler(BaseHTTPRequestHandler):
    server_version = "rea-web/0.1"
    jobs: Jobs  # sätts i main()

    def log_message(self, fmt: str, *args) -> None:  # tystare loggar
        if os.environ.get("REA_WEB_VERBOSE"):
            super().log_message(fmt, *args)

    # -- hjälpare
    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj, extra: dict | None = None) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", extra)

    def _err(self, status: int, msg: str) -> None:
        self._json(status, {"error": msg})

    def _authed(self) -> bool:
        if not CFG.token:
            return True
        auth = self.headers.get("Authorization", "")
        supplied = auth[7:] if auth.startswith("Bearer ") else ""
        if not supplied:
            c = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
            supplied = c["rea_token"].value if "rea_token" in c else ""
        return hmac.compare_digest(supplied.encode(), CFG.token.encode())

    def _serve_file(self, path: Path) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            return self._err(404, "Hittades inte")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in {"application/json"}:
            ctype += "; charset=utf-8"
        # Rapporterna är genererat HTML med text från videon: stäng av skript helt så att inget kan
        # nå API:t som inloggad användare. Bilder och klipp från samma server fungerar fortfarande.
        extra = {}
        if path.suffix == ".html" and path.parent != WEB_DIR:
            extra["Content-Security-Policy"] = (
                "default-src 'none'; img-src 'self' data:; media-src 'self'; "
                "style-src 'unsafe-inline'; font-src data:; script-src 'none'; base-uri 'none'")
        self._send(200, data, ctype, extra)

    # -- routing
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        url = urlparse(self.path)
        path = unquote(url.path)
        if path == "/api/login":
            return self._err(405, "Använd POST")
        if path == "/" or path == "/index.html":
            return self._serve_file(WEB_DIR / "index.html")
        if path == "/api/config":
            return self._json(200, {"ytdlp": CFG.ytdlp, "auth": bool(CFG.token), "authed": self._authed(),
                                    "max_mb": CFG.max_upload // (1024 * 1024), "vlm": CFG.use_vlm})
        if not self._authed():
            return self._err(401, "Inloggning krävs")
        if path == "/api/jobs":
            return self._json(200, self.jobs.list())
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})", path)
        if m:
            job = self.jobs.get(m.group(1))
            return self._json(200, self.jobs.public(job, with_log=True)) if job else self._err(404, "Okänt jobb")
        m = re.fullmatch(r"/jobs/([0-9a-f]{12})/report/(.*)", path)
        if m:
            job = self.jobs.get(m.group(1))
            if not job or job["status"] != "done":
                return self._err(404, "Rapporten finns inte")
            base = (self.jobs._path(job["id"]) / "out").resolve()
            target = (base / (m.group(2) or "report.html")).resolve()
            if base not in target.parents or not target.is_file():
                return self._err(404, "Hittades inte")
            return self._serve_file(target)
        return self._err(404, "Hittades inte")

    def do_POST(self) -> None:
        url = urlparse(self.path)
        path = url.path
        if path == "/api/login":
            return self._login()
        if not self._authed():
            return self._err(401, "Inloggning krävs")
        if path == "/api/jobs":
            return self._upload(parse_qs(url.query))
        if path == "/api/jobs/url":
            return self._from_url()
        return self._err(404, "Hittades inte")

    def do_DELETE(self) -> None:
        if not self._authed():
            return self._err(401, "Inloggning krävs")
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{12})", urlparse(self.path).path)
        if not m:
            return self._err(404, "Hittades inte")
        if self.jobs.delete(m.group(1)):
            return self._json(200, {"ok": True})
        return self._err(409, "Jobbet kan inte tas bort just nu")

    # -- åtgärder
    def _read_json(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= 64 * 1024:
                return None
            obj = json.loads(self.rfile.read(n))
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None

    def _login(self) -> None:
        body = self._read_json() or {}
        if CFG.token and hmac.compare_digest(str(body.get("token", "")).encode(), CFG.token.encode()):
            cookie = f"rea_token={CFG.token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"
            return self._json(200, {"ok": True}, {"Set-Cookie": cookie})
        return self._err(401, "Fel kod")

    def _upload(self, qs: dict) -> None:
        lang = (qs.get("lang") or ["en"])[0]
        name = safe_filename((qs.get("filename") or [""])[0])
        if lang not in LANGS:
            return self._err(400, "Ogiltigt språk")
        if not name:
            return self._err(400, "Filen måste vara en video: " + ", ".join(sorted(VIDEO_EXTS)))
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._err(411, "Content-Length saknas")
        if length <= 0:
            return self._err(400, "Tom fil")
        if length > CFG.max_upload:
            return self._err(413, f"Filen är större än {CFG.max_upload // (1024 * 1024)} MB")
        job = self.jobs.create(title=Path(name).stem, lang=lang, filename="input" + Path(name).suffix.lower())
        dest = self.jobs._path(job["id"]) / job["filename"]
        remaining = length
        try:
            with open(dest, "wb") as f:
                while remaining:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        raise ConnectionError("avbruten uppladdning")
                    f.write(chunk)
                    remaining -= len(chunk)
        except (ConnectionError, OSError):
            self.jobs.update(job["id"], status="error", error="Uppladdningen avbröts.", finished=time.time())
            return
        self.jobs.enqueue(job["id"])
        self._json(HTTPStatus.ACCEPTED, self.jobs.public(job))

    def _from_url(self) -> None:
        body = self._read_json()
        if body is None:
            return self._err(400, "Ogiltig JSON")
        url, lang = str(body.get("url", "")).strip(), body.get("lang", "en")
        if not CFG.ytdlp:
            return self._err(501, "yt-dlp är inte installerat på servern")
        if lang not in LANGS:
            return self._err(400, "Ogiltigt språk")
        u = urlparse(url)
        if u.scheme not in {"http", "https"} or not u.netloc or len(url) > 2000:
            return self._err(400, "Ange en http(s)-länk")
        job = self.jobs.create(title=u.netloc + u.path[:40], lang=lang, url=url)
        self.jobs.enqueue(job["id"])
        self._json(HTTPStatus.ACCEPTED, self.jobs.public(job))


def make_server(cfg: Config | None = None) -> ThreadingHTTPServer:
    global CFG
    if cfg:
        CFG = cfg
    Handler.jobs = Jobs(CFG)
    return ThreadingHTTPServer((CFG.host, CFG.port), Handler)


def main() -> None:
    srv = make_server()
    if CFG.host not in {"127.0.0.1", "localhost", "::1"} and not CFG.token:
        print("VARNING: servern lyssnar utanför localhost utan REA_WEB_TOKEN. Sätt en kod!")
    print(f"rea-web på http://{CFG.host}:{CFG.port}  (data: {CFG.data})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
