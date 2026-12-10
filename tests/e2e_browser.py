"""Gerçek Chromium ile form, dosya eki, oynatma ve ekran boyutu doğrulaması."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

from playwright.sync_api import expect, sync_playwright
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
MDN = "interactive-examples.mdn.mozilla.net"
CONTROLLED = "medya.example"
FLOWER = f"https://{MDN}/media/cc0-videos/flower.mp4"


def generate(path):
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=44100",
        "-t", "3", "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", str(path),
    ], check=True)


def probe(path):
    result = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries",
        "stream=codec_type,codec_name,width,height:format=duration,size", "-of", "json", str(path),
    ])
    return json.loads(result)


class ControlledResponse:
    def __init__(self, body, status, mime="video/mp4"):
        self.body, self.status, self.mime, self.offset = body, status, mime, 0

    def getheader(self, name, default=None):
        return {"Content-Type": self.mime, "Content-Length": str(len(self.body))}.get(name, default)

    def read1(self, count):
        data = self.body[self.offset:self.offset+count]
        self.offset += len(data)
        return data


def controlled_transport(real, sample):
    class Transport:
        def __new__(cls, host, **options):
            if host != CONTROLLED:
                return real(host, **options)
            return super().__new__(cls)

        def __init__(self, host, **options):
            self.path = ""

        def request(self, method, path, headers):
            self.path = path

        def getresponse(self):
            if self.path in {"/dosya.mp4", "/diger.mp4"}:
                return ControlledResponse(sample, 200)
            if self.path == "/sayfa":
                html = (b'<html><video title="Fragman" src="/dosya.mp4"></video>'
                        b'<video title="Bolum" src="/diger.mp4"></video></html>')
                return ControlledResponse(html, 200, "text/html")
            return ControlledResponse(b"", 403)

        def close(self):
            pass

    return Transport


def open_page(browser, base, **options):
    context = browser.new_context(base_url=base, accept_downloads=True, **options)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda message: errors.append(message.text)
            if message.type == "error" and "Content Security Policy" in message.text else None)
    incoming = page.goto(base, wait_until="networkidle")
    assert incoming.status == 200 and "script-src 'self'" in incoming.headers["content-security-policy"]
    expect(page.locator("#url")).to_be_visible()
    return context, page, errors


def start_job(page, link, fmt):
    page.locator("#url").fill(link)
    page.locator("#format").select_option(fmt)
    page.locator("#permitted").check()
    with page.expect_response(lambda response: response.url.endswith("/api/jobs")
                              and response.request.method == "POST") as submitted:
        page.locator("#submit").click()
    response = submitted.value
    assert response.status == 202, response.text()
    return response.json()["id"]


def playback(page, row):
    row.get_by_role("button", name="Ön izle").click()
    video = page.locator("#player video")
    expect(video).to_be_visible()
    video.evaluate("element => element.play()")
    page.wait_for_function("""() => {
        const video = document.querySelector('#player video');
        return video && video.videoWidth > 0 && video.currentTime > .2 && !video.error;
    }""")
    video.evaluate("element => { element.pause(); element.currentTime = 1.45; }")
    page.wait_for_function("""() => {
        const video = document.querySelector('#player video');
        return !video.seeking && Math.abs(video.currentTime - 1.45) < .1 && !video.error;
    }""")
    page.get_by_role("button", name="Kapat", exact=False).click()
    expect(page.locator("#player")).not_to_be_visible()


def download(page, data_root, temporary, link, fmt, label):
    jid = start_job(page, link, fmt)
    row = page.locator(f'.job[data-job-id="{jid}"]')
    try:
        expect(row).to_have_attribute("data-state", "ready", timeout=120000)
    except AssertionError as exc:
        details = page.request.get(f"/api/jobs/{jid}").json()
        raise AssertionError(f"{fmt} hazırlama başarısız: {details.get('state')} · {details.get('error_code')}") from exc
    server_path = data_root / jid / ("download." + fmt)
    expected = server_path.read_bytes()
    url = f"/api/jobs/{jid}/file"
    head = page.request.head(url)
    assert head.status == 200 and "attachment" in head.headers["content-disposition"]
    assert int(head.headers["content-length"]) == len(expected)
    response = page.request.get(url, headers={"Range": "bytes=0-31"})
    assert response.status == 206 and response.body() == expected[:32]
    anchor = row.locator(".download")
    expect(anchor).to_have_attribute("href", url)
    with page.expect_download() as result:
        anchor.click()
    downloaded = result.value
    assert downloaded.failure() is None and downloaded.suggested_filename.endswith("." + fmt)
    saved = temporary / (label + "." + fmt)
    downloaded.save_as(saved)
    digest = hashlib.sha256(saved.read_bytes()).hexdigest()
    assert digest == hashlib.sha256(expected).hexdigest()
    assert len(expected) == saved.stat().st_size > 1000
    info = probe(saved)
    assert any(stream["codec_type"] == "audio" for stream in info["streams"])
    assert any(stream["codec_type"] == "video" for stream in info["streams"]) == (fmt == "mp4")
    assert float(info["format"]["duration"]) > 1.5
    if fmt == "mp4":
        playback(page, row)
    return {"ortam": label, "bicim": fmt, "sha256": digest, "ffprobe": info}


def layouts(browser, base, artifacts):
    for width, height in [(360, 800), (390, 844), (768, 1024), (1280, 900), (1440, 1000)]:
        context, page, problems = open_page(browser, base, viewport={"width": width, "height": height},
                                            reduced_motion="reduce")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator("#boat-stage .anim-boat").evaluate("node => getComputedStyle(node).animationName") == "none"
        assert page.locator("#url").bounding_box()["width"] > 100
        theme = page.locator("#theme")
        if width == 1280:
            theme.focus()
            page.keyboard.press("Enter")
            expect(page.locator("html")).to_have_attribute("data-theme", "dark")
            page.reload(wait_until="networkidle")
            expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        if artifacts:
            page.screenshot(path=artifacts / "screenshots" / f"{width}.png", full_page=True)
        if width == 390:
            page.locator("body").evaluate("node => { node.style.zoom = '1.25'; }")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not problems, problems
        context.close()


def source_selection(page):
    jid = start_job(page, f"https://{CONTROLLED}/sayfa", "mp4")
    row = page.locator(f'.job[data-job-id="{jid}"]')
    expect(row).to_have_attribute("data-state", "awaiting_selection")
    form = row.locator("[data-select]")
    select = form.locator("select").first
    expect(select).to_be_visible()
    select.select_option(index=2)
    form.get_by_role("button").click()
    expect(row).to_have_attribute("data-state", "ready", timeout=30000)
    expect(row.locator(".download")).to_be_visible()
    return jid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="MDN CC0 örneğini gerçek HTTPS üzerinden de indir.")
    parser.add_argument("--artifacts", type=Path, help="Ekran görüntüleri ve FFprobe raporu dizini.")
    options = parser.parse_args()
    if options.artifacts:
        (options.artifacts / "screenshots").mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="ti-e2e-") as directory:
        temporary = Path(directory)
        data_root = temporary / "jobs"
        os.environ.update(TI_DATA_DIR=str(data_root), TI_ALLOWED_HOSTS=f"{CONTROLLED},{MDN}", TI_WEB="0")
        os.environ.pop("RENDER", None)
        import app
        import media

        source = temporary / "source.mp4"
        generate(source)
        original = media.PinnedHTTPS
        media.PinnedHTTPS = controlled_transport(original, source.read_bytes())
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        base = "http://127.0.0.1:" + str(listener.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(app.app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic()+15
            while not server.started and time.monotonic() < deadline:
                time.sleep(.05)
            assert server.started, "Tarayıcı testi için yerel sunucu başlamadı."
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="chromium")
                layouts(browser, base, options.artifacts)
                context, page, errors = open_page(browser, base, viewport={"width": 1440, "height": 1000})
                results = []
                for fmt in ("mp4", "mp3"):
                    results.append(download(page, data_root, temporary, f"https://{CONTROLLED}/dosya.mp4",
                                            fmt, "kontrollu"))
                if options.artifacts:
                    page.locator("#dosyalar").screenshot(path=options.artifacts / "screenshots" / "1440-hazir.png")
                selected = source_selection(page)
                with app.STORE.lock:
                    app.STORE.jobs[selected].view["expires_at"] = time.time() - 1
                assert page.request.get(f"/api/jobs/{selected}/file").status == 410
                page.locator("#refresh").click()
                expired = page.locator(f'.job[data-job-id="{selected}"]')
                expect(expired).to_have_attribute("data-state", "expired")
                expect(expired.locator(".download")).not_to_be_visible()
                denied = start_job(page, f"https://{CONTROLLED}/erisim.mp4", "mp4")
                row = page.locator(f'.job[data-job-id="{denied}"]')
                expect(row).to_have_attribute("data-state", "failed")
                assert page.request.get(f"/api/jobs/{denied}").json()["error_code"] == "ACCESS_RESTRICTED"
                expect(row.locator(".download")).not_to_be_visible()
                if options.live:
                    for fmt in ("mp4", "mp3"):
                        results.append(download(page, data_root, temporary, FLOWER, fmt, "mdn-canli"))
                assert not errors, errors
                evidence = {"chromium": browser.version, "gorunumler_px": [360, 390, 768, 1280, 1440],
                            "testler": ["dosya eki", "aralık isteği", "FFprobe", "özet eşleşmesi",
                                        "oynatma ve ileri sarma", "kaynak seçimi", "403", "410", "tema",
                                        "yakınlaştırma", "azaltılmış hareket"],
                            "indirmeler": results}
                context.close()
                browser.close()
                report = json.dumps(evidence, ensure_ascii=False, indent=2)
                if options.artifacts:
                    (options.artifacts / "tarayici-raporu.json").write_text(report+"\n", encoding="utf-8")
                print(report)
        finally:
            server.should_exit = True
            thread.join(20)
            listener.close()
            media.PinnedHTTPS = original


if __name__ == "__main__":
    main()
