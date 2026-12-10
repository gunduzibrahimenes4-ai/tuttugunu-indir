"""Docker imajını gerçek HTTP istekleriyle denetler. Dış medya deneyi isteğe bağlıdır."""
from __future__ import annotations

import argparse
from base64 import b64encode
from http.client import HTTPConnection
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time


DOMAIN = "ti-dogrulama.invalid"
ORIGIN = f"https://{DOMAIN}"
SAMPLE = "https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4"
CONTAINER_PORT = 10810


def docker(*args: str, environment: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["docker", *args], env=environment, text=True, capture_output=True, timeout=75, check=True
    )
    return (result.stdout + result.stderr).strip() if args[0] == "logs" else result.stdout.strip()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def request(
    port: int, path: str, headers: dict[str, str], payload: dict | None = None
) -> tuple[int, dict[str, str], bytes]:
    connection = HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        body = None if payload is None else json.dumps(payload).encode()
        explicit_headers = dict(headers, Host=DOMAIN)
        if body is not None:
            explicit_headers.update({"Origin": ORIGIN, "Content-Type": "application/json"})
        connection.request("GET" if body is None else "POST", path, body, explicit_headers)
        response = connection.getresponse()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, response.read()
    finally:
        connection.close()


def wait_ready(port: int, auth: dict[str, str]) -> None:
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            if request(port, "/health", {})[0] == request(port, "/ready", auth)[0] == 200:
                return
        except OSError:
            pass
        time.sleep(0.25)
    raise RuntimeError("Kapsayıcı /health ve /ready denetimlerine yanıt vermedi.")


def authenticate(port: int, auth: dict[str, str]) -> dict[str, str]:
    require(request(port, "/", {})[0] == 401, "Parolasız web isteğinin reddedilmesi bekleniyordu.")
    status, headers, _ = request(port, "/", auth)
    cookie = SimpleCookie()
    cookie.load(headers.get("set-cookie", ""))
    require(status == 200 and "ti_session" in cookie, "Doğru parolayla oturum kurulamadı.")
    session = cookie["ti_session"]
    require(
        bool(session["secure"] and session["httponly"]) and session["samesite"].lower() == "strict",
        "HTTPS oturum çerezi bayrakları eksik.",
    )
    return dict(auth, Cookie=session.OutputString(attrs=[]))


def verify_live_download(port: int, session: dict[str, str]) -> None:
    require(bool(shutil.which("ffprobe")), "Dış medya deneyi için ana makinede FFprobe gerekiyor.")
    status, _, body = request(port, "/api/jobs", session, {"url": SAMPLE, "format": "mp4", "permitted": True})
    require(status == 202, f"İzinli dış örnek için iş açılamadı (HTTP {status}).")
    jid = json.loads(body)["id"]

    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status, _, body = request(port, f"/api/jobs/{jid}", session)
        require(status == 200, f"İş durumu okunamadı (HTTP {status}).")
        job = json.loads(body)
        if job["state"] == "ready":
            break
        require(job["state"] != "failed", f"İş başarısız ({job.get('error_code') or 'bilinmiyor'}).")
        time.sleep(0.5)
    else:
        raise RuntimeError("Dış örnek zamanında hazırlanamadı.")

    status, headers, saved = request(port, f"/api/jobs/{jid}/file", session)
    require(
        status == 200 and headers.get("content-disposition", "").startswith("attachment") and bool(saved),
        "İndirilebilir dosya yanıtı alınamadı.",
    )
    require(int(headers.get("content-length", "0")) == len(saved), "Dosya boyutu HTTP yanıtıyla uyuşmuyor.")
    partial = request(port, f"/api/jobs/{jid}/file", dict(session, Range="bytes=0-63"))
    require(partial[0] == 206 and partial[2] == saved[:64], "206 kısmi yanıtı uyuşmuyor.")
    with tempfile.TemporaryDirectory(prefix="ti-docker-") as folder:
        output = Path(folder) / "indirilen.mp4"
        output.write_bytes(saved)
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(output)],
            capture_output=True, text=True, timeout=20, check=True,
        )
    meta = json.loads(result.stdout)
    require(
        any(stream["codec_type"] == "video" for stream in meta["streams"]) and float(meta["format"]["duration"]) > 0,
        "FFprobe indirilen MP4 akışını doğrulayamadı.",
    )
    print(f"Kapsayıcıdan kaydedilen izinli MP4 doğrulandı ({len(saved)} bayt, HTTP 206, FFprobe).")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="tuttugunu-indir:dogrulama", help="Önceden derlenmiş Docker imajı.")
    parser.add_argument("--live", action="store_true", help="İzinli MDN örneğini dış HTTPS üzerinden de indir.")
    args = parser.parse_args()
    require(bool(shutil.which("docker")), "Docker kurulumu bulunamadı.")
    name = f"ti-dogrulama-{secrets.token_hex(6)}"
    password = secrets.token_urlsafe(32)
    auth = {"Authorization": "Basic " + b64encode(f"videoal:{password}".encode()).decode()}
    environment = dict(os.environ, TI_PASSWORD=password)
    started = False
    try:
        docker(
            "run", "--detach", "--name", name, "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--publish", f"127.0.0.1::{CONTAINER_PORT}", "--env", f"PORT={CONTAINER_PORT}", "--env",
            f"TI_ORIGIN={ORIGIN}", "--env", "TI_PASSWORD", args.image, environment=environment,
        )
        started = True
        mapping = docker("port", name, f"{CONTAINER_PORT}/tcp").splitlines()[0]
        port = int(mapping.rsplit(":", 1)[-1])
        wait_ready(port, auth)
        require(docker("exec", name, "id", "-u") != "0", "Kapsayıcı root yetkisiyle çalışıyor.")
        for tool in ("ffmpeg", "ffprobe"):
            require(docker("exec", name, tool, "-version"), f"Kapsayıcıda {tool} bulunamadı.")
        session = authenticate(port, auth)
        require(request(port, "/api/config", session)[0] == 200, "Oturumlu API isteği başarısız.")
        if args.live:
            verify_live_download(port, session)
        docker("restart", "--time", "10", name)
        wait_ready(port, auth)
        require(request(port, "/api/config", session)[0] == 200, "Yeniden başlatma sonrası API yanıt vermedi.")
        logs = docker("logs", name)
        require(password not in logs and auth["Authorization"][6:] not in logs, "Günlükte gizli bilgi saptandı.")
        print("Docker HTTP denetimi geçti. PORT, yetkisiz/yetkili erişim, araçlar ve yeniden başlatma doğrulandı.")
    finally:
        if started:
            docker("rm", "-f", name)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError, OSError) as error:
        raise SystemExit(f"Docker denetimi tamamlanamadı: {error}") from None
