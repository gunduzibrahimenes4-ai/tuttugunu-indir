from __future__ import annotations

import base64
from collections import OrderedDict
from contextlib import asynccontextmanager
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from jobs import JobError, JobInput, JobStore, TTL
from media import FORMATS, Fetcher, MediaError
from providers import GENERAL, PROVIDERS, provider_for
from resolvers import isolated_from_environment


ROOT = Path(__file__).resolve().parent
WEB = bool(os.getenv("RENDER") or os.getenv("TI_WEB") == "1")
PASSWORD = os.getenv("TI_PASSWORD") or os.getenv("VIDEOAL_WEB_PASSWORD", "")
USERNAME = os.getenv("TI_USERNAME", "videoal")
ORIGIN = (os.getenv("TI_ORIGIN") or os.getenv("RENDER_EXTERNAL_URL") or os.getenv("VIDEOAL_PUBLIC_ORIGIN") or "").rstrip("/")
HOSTS = frozenset(name.strip().lower().encode("idna").decode("ascii") for name in
                  os.getenv("TI_ALLOWED_HOSTS", os.getenv("VIDEOAL_ALLOWED_HOSTS",
                            "commons.wikimedia.org,upload.wikimedia.org,interactive-examples.mdn.mozilla.net")).split(",")
                  if name.strip())
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
try:
    LIMIT = int(os.getenv("TI_MAX_MIB", "64")) * 1024**2
    SECONDS = int(os.getenv("TI_STAGE_SECONDS", "180"))
    SEGMENTS = int(os.getenv("TI_MAX_SEGMENTS", "500"))
    origin = urlsplit(ORIGIN)
    valid_origin = (
        origin.scheme == "https" and origin.netloc == origin.hostname and
        DOMAIN.fullmatch(origin.hostname or "") and not (origin.path or origin.query or origin.fragment)
    )
except (UnicodeError, ValueError):
    raise RuntimeError("CONFIG_ERROR: Ortam ayarlarının biçimini kontrol et.") from None
if not 8 * 1024**2 <= LIMIT <= 2048 * 1024**2 or not 60 <= SECONDS <= 1800 or not 500 <= SEGMENTS <= 4000:
    raise RuntimeError("CONFIG_ERROR: TI_MAX_MIB 8–2048, TI_STAGE_SECONDS 60–1800 ve TI_MAX_SEGMENTS 500–4000 olmalı.")
if WEB and (len(PASSWORD) < 24 or not valid_origin or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", USERNAME)):
    raise RuntimeError("CONFIG_ERROR: HTTPS adresi, geçerli kullanıcı adı ve en az 24 karakterli parola gerekli.")
if not HOSTS or any(len(name) > 253 or not DOMAIN.fullmatch(name) for name in HOSTS):
    raise RuntimeError("CONFIG_ERROR: Tam izinli alan adları gerekli.")

state_home = Path(os.getenv("LOCALAPPDATA") or os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
DATA = Path(os.getenv("TI_DATA_DIR") or state_home / "tuttugunu-indir" / ("web" if WEB else "yerel")).absolute()
ANALYZER = isolated_from_environment(HOSTS)
STORE = JobStore(DATA, HOSTS, LIMIT, analyzer=ANALYZER, seconds=SECONDS, segments=SEGMENTS)
TOOLS = {}
SECURITY = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "media-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
}

def tool_version(name):
    path = shutil.which(name)
    if path is None:
        return None
    try:
        result = subprocess.run([path, "-version"], capture_output=True, timeout=4, check=True)
        return result.stdout.decode("utf-8", errors="replace").splitlines()[0][:160]
    except (OSError, IndexError, subprocess.SubprocessError):
        return None


@asynccontextmanager
async def lifespan(_):
    TOOLS.update({name: tool_version(name) for name in ("ffmpeg", "ffprobe")})
    if ANALYZER:
        ANALYZER.start()
    try:
        STORE.start()
        yield
    finally:
        try:
            STORE.shutdown()
        finally:
            if ANALYZER:
                ANALYZER.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


class RateLimit:
    def __init__(self, capacity=2048):
        self.capacity = capacity
        self.counts = OrderedDict()
        self.lock = threading.Lock()

    def take(self, key, maximum, period):
        now = time.monotonic()
        with self.lock:
            reset, count = self.counts.get(key, (now+period, 0))
            if now >= reset:
                reset, count = now+period, 0
            if count >= maximum:
                return False
            self.counts[key] = reset, count+1
            self.counts.move_to_end(key)
            if len(self.counts) > self.capacity:
                self.counts.popitem(last=False)
            return True


RATES = RateLimit()


def auth(header):
    try:
        scheme, encoded = header.split(" ", 1)
        if scheme.lower() != "basic" or len(encoded) > 2048:
            return False
        expected = (USERNAME + ":" + PASSWORD).encode("utf-8")
        return hmac.compare_digest(base64.b64decode(encoded, validate=True), expected)
    except (ValueError, TypeError):
        return False


SESSION = re.compile(r"([a-f0-9]{48})\.([0-9]{1,13})\.([a-f0-9]{64})\Z")
SESSION_AGE = 86400


def sign(payload):
    scope = (USERNAME + "\0" + PASSWORD + "\0" + ORIGIN) if WEB else "yerel"
    scoped_key = hmac.digest(STORE.session_key, scope.encode(), "sha256")
    return hmac.digest(scoped_key, payload.encode(), "sha256").hex()


def session(cookie):
    now = int(time.time())
    match = SESSION.fullmatch(cookie)
    if match is not None:
        owner, expiry, sig = match.groups()
        if now < int(expiry) <= now+SESSION_AGE and hmac.compare_digest(sig, sign(owner+"."+expiry)):
            return owner, None
    owner = secrets.token_hex(24)
    payload = f"{owner}.{now+SESSION_AGE}"
    return owner, payload+"."+sign(payload)


def api_error(status, code, message, trace_id=None, headers=None):
    return JSONResponse({"detail": {"code": code, "message": message, "trace_id": trace_id or secrets.token_hex(8)}},
                        status_code=status, headers=headers)


@app.exception_handler(JobError)
async def job_error(_, exc):
    return api_error(exc.status, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def input_error(_, exc):
    field = exc.errors()[0]["loc"]
    if field and field[-1] == "url":
        return api_error(422, "INVALID_URL", "Geçerli bir HTTPS medya bağlantısı gir.")
    return api_error(422, "INVALID_INPUT", "İstek alanlarını ve seçilen çıktı biçimini kontrol et.")


@app.exception_handler(StarletteHTTPException)
async def http_error(_, exc):
    messages = {404: "Adres bulunamadı.", 405: "Bu istek yöntemi kullanılamıyor."}
    return api_error(exc.status_code, "HTTP_ERROR", messages.get(exc.status_code, "İstek tamamlanamadı."),
                     headers=exc.headers)


@app.exception_handler(sqlite3.Error)
async def storage_error(_, exc):
    return api_error(503, "INSUFFICIENT_STORAGE", "İşlem kaydı depolanamadı. Biraz sonra yeniden dene.")


def secure(response):
    response.headers.update(SECURITY)
    if WEB:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


@app.middleware("http")
async def protect(request: Request, call_next):
    if request.url.path in {"/health", "/ready"} and request.method in {"GET", "HEAD"}:
        return secure(await call_next(request))

    raw_host = request.headers.get("host", "").lower()
    client = request.client.host if request.client else ""
    if WEB and raw_host != urlsplit(ORIGIN).netloc:
        return secure(api_error(400, "INVALID_HOST", "Sunucu adresi doğrulanamadı."))
    if not WEB and (not re.fullmatch(r"(?:127\.0\.0\.1|localhost|testserver)(?::\d{1,5})?", raw_host)
                    or client not in {"127.0.0.1", "::1", "testclient"}):
        return secure(api_error(403, "ACCESS_DENIED", "Uygulama yalnızca bu cihazdan kullanılabilir."))
    if WEB and not auth(request.headers.get("authorization", "")):
        if not RATES.take(("giris", client), 15, 60):
            return secure(api_error(429, "RATE_LIMIT", "Çok fazla giriş denemesi yapıldı. Bir dakika bekle.",
                                    headers={"Retry-After": "60"}))
        return secure(api_error(401, "ACCESS_DENIED", "Uygulamayı kullanmak için giriş yap.",
                                headers={"WWW-Authenticate": 'Basic realm="Tuttugunu Indir", charset="UTF-8"'}))
    changing = request.method not in ("GET", "HEAD", "OPTIONS")
    if changing:
        if request.headers.get("origin") != (ORIGIN if WEB else "http://"+raw_host):
            return secure(api_error(403, "ACCESS_DENIED", "İstek kaynağı doğrulanamadı. Sayfayı yeniden aç."))
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return secure(api_error(415, "INVALID_INPUT", "İstek JSON biçiminde olmalı."))
        length = request.headers.get("content-length", "")
        if (not re.fullmatch(r"\d{1,4}", length) or int(length) > 8192
                or request.headers.get("transfer-encoding")):
            return secure(api_error(413, "SIZE_LIMIT", "İstek boyutu sınırı aşıldı."))
    owner, fresh = session(request.cookies.get("ti_session", ""))
    request.state.sid = owner
    if WEB and request.url.path.startswith("/api/") and (
        not RATES.take(("api", owner), 180, 60) or not RATES.take(("api-sunucu",), 1200, 60)
        or (changing and not RATES.take(("degisiklik-sunucu",), 90, 60))
    ):
        return secure(api_error(429, "RATE_LIMIT", "Sunucu istek sınırına ulaşıldı. Bir dakika bekle.",
                                headers={"Retry-After": "60"}))
    if changing and not RATES.take(("islem", owner), 24, 60):
        return secure(api_error(429, "RATE_LIMIT", "Kısa sürede çok fazla işlem yapıldı. Bir dakika bekle.",
                                headers={"Retry-After": "60"}))
    response = secure(await call_next(request))
    if fresh:
        response.set_cookie("ti_session", fresh, httponly=True, secure=WEB, samesite="strict", max_age=SESSION_AGE)
    return response


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    url: str = Field(min_length=8, max_length=4096)
    format: str = "mp4"
    quality: int = 0
    permitted: bool = False
    show_options: bool = False


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_id: str = Field(min_length=1, max_length=96)
    variant_id: str | None = Field(default=None, min_length=1, max_length=96)


class LeasedFile(FileResponse):
    def __init__(self, jid, *args, **kwargs):
        self.jid = jid
        super().__init__(*args, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            STORE.release(self.jid)


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok"}


@app.api_route("/ready", methods=["GET", "HEAD"])
def ready():
    if (all(TOOLS.get(tool) for tool in ("ffmpeg", "ffprobe")) and not STORE.stop.is_set()
            and (not ANALYZER or ANALYZER.available.get("yt-dlp"))):
        return {"status": "ok"}
    return JSONResponse({"status": "hazir_degil"}, status_code=503)


@app.get("/")
def index():
    return FileResponse(ROOT / "static/index.html")


@app.get("/api/config")
def config():
    engines = ANALYZER.available if ANALYZER else {}
    platforms = []
    verified_samples = {"wikimedia", "archive"}
    for provider in PROVIDERS:
        enabled = bool(HOSTS.intersection(provider.hosts))
        methods = []
        if enabled and provider.policy != "subscription":
            methods.append("Statik sayfa")
            if provider.extractors and engines.get("yt-dlp"):
                methods.append("yt-dlp")
            if provider.policy == "public" and engines.get("playwright"):
                methods.append("Chromium")
        platforms.append({
            "name": provider.name, "key": provider.key, "methods": methods,
            "configured": enabled, "policy": provider.policy,
            "state": "ornek_indirme_dogrulandi" if provider.key in verified_samples else "platform_dogrulanmadi",
        })
    return {"limit": LIMIT//1024**2, "hosts": sorted(HOSTS), "ttl": TTL//60,
            "formats": list(FORMATS), "web": WEB, "mode": "izin_listeli",
            "stage_seconds": SECONDS, "segment_limit": SEGMENTS,
            "engines": {"static": True, "yt-dlp": bool(engines.get("yt-dlp")), "playwright": bool(engines.get("playwright"))},
            "supported_sources": ["Doğrudan HTTPS", "Standart HTML", "Şifresiz HLS VOD", "Şifresiz statik DASH"],
            "platforms": platforms}


@app.get("/api/jobs")
def list_jobs(request: Request):
    return STORE.list(request.state.sid)


@app.post("/api/jobs", status_code=202)
def start(payload: Input, request: Request):
    if not payload.permitted:
        raise JobError(400, "ACCESS_DENIED", "İndirme yetkini onayla.")
    if payload.format not in FORMATS or payload.quality not in (0, 360, 480, 720, 1080, 1440, 2160):
        raise JobError(400, "FORMAT_UNSUPPORTED", "Geçerli bir çıktı biçimi ve çözünürlük seç.")
    try:
        parsed = Fetcher(HOSTS, LIMIT).check(payload.url)
    except MediaError as exc:
        code, message = exc.code, str(exc)
        if code == "HOST_NOT_ALLOWED":
            profile = provider_for(payload.url)
            if profile is not GENERAL:
                message = f"{profile.name} bu kurulumun izin listesinde değil."
        raise JobError(400, code, message) from None
    key = request.headers.get("idempotency-key")
    if key and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", key):
        raise JobError(400, "INVALID_INPUT", "İstek anahtarı geçersiz.")
    return STORE.submit(request.state.sid, JobInput(parsed._replace(fragment="").geturl(), parsed.hostname,
                                                   payload.format, payload.quality, payload.show_options), key)


@app.get("/api/jobs/{jid}")
def get_job(jid: str, request: Request):
    return STORE.get(request.state.sid, jid)


@app.post("/api/jobs/{jid}/select", status_code=202)
def select(jid: str, payload: Choice, request: Request):
    return STORE.select(request.state.sid, jid, payload.source_id, payload.variant_id)


@app.post("/api/jobs/{jid}/cancel", status_code=202)
def cancel_job(jid: str, request: Request):
    return STORE.cancel_job(request.state.sid, jid)


@app.post("/api/jobs/{jid}/retry", status_code=202)
def retry(jid: str, request: Request):
    return STORE.retry(request.state.sid, jid)


def deliver(jid, request, playback):
    if "," in request.headers.get("range", ""):
        raise JobError(416, "INVALID_RANGE", "Bu istek tek bir dosya aralığı içermeli.")
    view, path = STORE.acquire(request.state.sid, jid, playback)
    return LeasedFile(jid, path, media_type=FORMATS[view["format"]][1],
                      filename=None if playback else view["output_filename"],
                      content_disposition_type="inline" if playback else "attachment")


@app.api_route("/api/jobs/{jid}/file", methods=["GET", "HEAD"])
def download(jid: str, request: Request):
    return deliver(jid, request, False)


@app.api_route("/api/jobs/{jid}/play", methods=["GET", "HEAD"])
def play(jid: str, request: Request):
    return deliver(jid, request, True)


@app.post("/api/jobs/{jid}/delete")
def delete(jid: str, request: Request):
    return STORE.delete(request.state.sid, jid)


@app.get("/api/jobs/{jid}/diagnostics")
def diagnostics(jid: str, request: Request):
    report = STORE.diagnostic(request.state.sid, jid)
    report["araclar"] = TOOLS
    return Response(json.dumps(report, ensure_ascii=False, indent=2), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="tuttugunu-indir-{jid[:8]}-teshis.json"'})
