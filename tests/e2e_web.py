"""Gerçek Chromium ile HTTPS pilot girişi ve MDN dosya kaydı."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

from playwright.sync_api import sync_playwright
import uvicorn

from e2e_browser import FLOWER, MDN, open_page, probe, start_job


DOMAIN = "ti-dogrulama.invalid"
ORIGIN = f"https://{DOMAIN}"


def certificate(folder):
    git = shutil.which("git")
    git_root = Path(git).parent.parent if git else Path()
    windows_openssl = git_root / "usr/bin/openssl.exe"
    openssl = shutil.which("openssl")
    if not openssl and os.name == "nt" and windows_openssl.is_file():
        openssl = str(windows_openssl)
    if not openssl:
        raise RuntimeError("HTTPS browser denetimi için OpenSSL gerekiyor.")
    key, cert = folder / "key.pem", folder / "cert.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", f"/CN={DOMAIN}",
         "-addext", f"subjectAltName=DNS:{DOMAIN}", "-keyout", str(key), "-out", str(cert)],
        capture_output=True, check=True,
    )
    return key, cert


def verify_browser(port, temporary, data, password):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="chromium", args=[f"--host-resolver-rules=MAP {DOMAIN} 127.0.0.1:{port}", "--no-proxy-server"]
        )
        # Sertifika istisnası yalnız geçici, döngü adresine eşlenen test bağlamındadır.
        anon = browser.new_context(ignore_https_errors=True)
        challenge = anon.new_page()
        assert challenge.goto(ORIGIN + "/health").status == 200
        assert challenge.evaluate("async () => (await fetch('/', {credentials: 'omit'})).status") == 401
        anon.close()
        auth = {"username": "videoal", "password": password}
        context, page, errors = open_page(browser, ORIGIN, ignore_https_errors=True, http_credentials=auth)
        cookie = next(item for item in context.cookies(ORIGIN) if item["name"] == "ti_session")
        assert cookie["secure"] and cookie["httpOnly"] and cookie["sameSite"] == "Strict"

        jid = start_job(page, FLOWER, "mp4")
        url = f"/api/jobs/{jid}/file"
        anchor = page.locator(f'a[href="{url}"]')
        anchor.wait_for(timeout=120000, state="visible")
        with page.expect_download() as event:
            anchor.click()
        saved = temporary / "kaydedilen.mp4"
        event.value.save_as(saved)
        expected = hashlib.sha256((data / jid / "download.mp4").read_bytes()).hexdigest()
        assert hashlib.sha256(saved.read_bytes()).hexdigest() == expected

        info = probe(saved)
        video = next(stream for stream in info["streams"] if stream["codec_type"] == "video")
        assert float(info["format"]["duration"]) > 0 and not errors
        other, outsider, _ = open_page(browser, ORIGIN, ignore_https_errors=True, http_credentials=auth)
        assert outsider.evaluate("async path => (await fetch(path)).status", url) == 404
        other.close()
        context.close()
        print(json.dumps({
            "sonuc": "geçti", "chromium": browser.version, "https": True, "parolasiz": 401, "parolali": 200,
            "is": 202, "farkli_oturum": 404, "boyut": saved.stat().st_size, "sha256": expected,
            "genislik": video["width"], "yukseklik": video["height"], "sure": info["format"]["duration"],
        }, ensure_ascii=False))
        browser.close()


def main():
    with tempfile.TemporaryDirectory(prefix="ti-web-tls-") as work, socket.socket() as listener:
        temporary = Path(work)
        data = temporary / "isler"
        password = secrets.token_urlsafe(32)
        key, cert = certificate(temporary)
        os.environ.update(
            TI_WEB="1", TI_ORIGIN=ORIGIN, TI_DATA_DIR=str(data), TI_PASSWORD=password, TI_USERNAME="videoal",
            TI_ALLOWED_HOSTS=MDN,
        )
        import app

        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app.app, ssl_keyfile=str(key), ssl_certfile=str(cert), proxy_headers=False, access_log=False,
            log_level="error",
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.05)
            assert server.started, "Yerel HTTPS test sunucusu başlamadı."
            verify_browser(port, temporary, data, password)
        finally:
            server.should_exit = True
            thread.join(20)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"HTTPS denetimi tamamlanamadı: {error}")
