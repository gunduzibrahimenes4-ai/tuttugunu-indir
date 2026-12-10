"""Normal JS sayfasından gerçek Chromium keşfi ve ikinci Chromium ile dosya kaydı."""
import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time

from playwright.sync_api import expect, sync_playwright
import uvicorn

from e2e_browser import CONTROLLED, controlled_transport, generate, open_page, probe, start_job


PAGE = f"https://{CONTROLLED}/dinamik"
TRACK = f"https://{CONTROLLED}/dosya.mp4"


class TestBroker:
    def __init__(self, media):
        self.media = media
        self.requests = []

    def request(self, url, method="GET", *, sample=False):
        self.requests.append((url, method))
        if url == PAGE:
            body = b"""<!doctype html><meta charset="utf-8"><title>Kontrollu dinamik sayfa</title>
             <script>fetch('/player.json').then(r => r.json()).then(data => {
               const movie = document.createElement('video');
               movie.preload = 'metadata'; movie.src = data.videoUrl;
               document.body.append(movie);
             });</script><body></body>"""
            return {"status": 200, "headers": {"Content-Type": "text/html"}, "body": body}
        if url == f"https://{CONTROLLED}/player.json":
            body = json.dumps({"videoUrl": TRACK}).encode()
            return {"status": 200, "headers": {"Content-Type": "application/json"}, "body": body}
        if url == TRACK:
            return {"status": 200, "headers": {"Content-Type": "video/mp4"}, "body": self.media[:16384]}
        raise AssertionError("Kontrollü tarayıcı çözümleyicisi beklenmeyen bir adres istedi.")


class ControlledWorker:
    available = {"playwright": True}

    def __init__(self, client):
        self.client = client

    def allowed(self, fetch, url, profile):
        return {CONTROLLED}

    def analyze(self, fetch, url, hosts, engine):
        from analyzer import browser_find
        from providers import provider_for

        assert engine == "playwright" and hosts == {CONTROLLED}
        return browser_find(url, provider_for(url), self.client)


def main():
    with tempfile.TemporaryDirectory(prefix="ti-dynamic-") as work, socket.socket() as listener:
        temp = Path(work)
        data = temp / "jobs"
        source = temp / "sample.mp4"
        generate(source)
        sample = source.read_bytes()
        broker = TestBroker(sample)

        os.environ.update(TI_WEB="0", TI_DATA_DIR=str(data), TI_ALLOWED_HOSTS=CONTROLLED)
        os.environ.pop("RENDER", None)
        import app
        import media

        app.STORE.analyzer = ControlledWorker(broker)
        original = media.PinnedHTTPS
        existing = controlled_transport(original, sample)

        class DynamicTransport(existing):
            def getresponse(self):
                if self.path == "/dinamik":
                    from e2e_browser import ControlledResponse
                    return ControlledResponse(b"<html><title>Sayfa</title><script>/* player */</script></html>",
                                              200, "text/html")
                return super().getresponse()

        media.PinnedHTTPS = DynamicTransport
        listener.bind(("127.0.0.1", 0))
        address = "http://127.0.0.1:" + str(listener.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(app.app, access_log=False, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic()+15
            while not server.started and time.monotonic() < deadline:
                time.sleep(.05)
            assert server.started
            with sync_playwright() as playwright, playwright.chromium.launch(channel="chromium") as browser:
                context, page, errors = open_page(browser, address)
                jid = start_job(page, PAGE, "mp4")
                row = page.locator(f'.job[data-job-id="{jid}"]')
                try:
                    expect(row).to_have_attribute("data-state", "ready", timeout=40000)
                except AssertionError as error:
                    job = page.request.get(f"/api/jobs/{jid}").json()
                    raise AssertionError(f"Dinamik işin durumu: {job['state']}, {job.get('error_code')}") from error
                with page.expect_download() as result:
                    row.locator(".download").click()
                saved = temp / "kayit.mp4"
                result.value.save_as(saved)
                assert not errors and result.value.failure() is None
                digest = hashlib.sha256(saved.read_bytes()).hexdigest()
                assert digest == hashlib.sha256((data / jid / "download.mp4").read_bytes()).hexdigest()
                info = probe(saved)
                assert {item["codec_type"] for item in info["streams"]} >= {"audio", "video"}
                assert (f"https://{CONTROLLED}/player.json", "GET") in broker.requests
                assert (TRACK, "GET") in broker.requests
                report = page.request.get(f"/api/jobs/{jid}/diagnostics").json()
                assert [event["engine"] for event in report["olaylar"] if event["event"] == "resolver"] == [
                    "static", "playwright",
                ]
                print(json.dumps({"sonuc": "geçti", "sha256": digest, "ffprobe": info}, ensure_ascii=False))
                context.close()
        finally:
            server.should_exit = True
            thread.join(20)
            media.PinnedHTTPS = original


if __name__ == "__main__":
    main()
