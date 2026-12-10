"""64 MiB üstü sentetik medyayı dosyadan akıtıp Chromium ile diske kaydeder."""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time

from playwright.sync_api import expect, sync_playwright
import uvicorn

from e2e_browser import CONTROLLED, open_page, probe, start_job


def main():
    with tempfile.TemporaryDirectory(prefix="ti-large-") as folder, socket.socket() as listener:
        temp = Path(folder)
        source = temp / "buyuk.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "23", "-c:v", "libx264",
            "-preset", "ultrafast", "-b:v", "32M", "-minrate", "32M", "-maxrate", "32M", "-bufsize", "32M",
            "-x264-params", "nal-hrd=cbr", "-c:a", "aac", "-movflags", "+faststart", str(source),
        ], check=True)
        amount = source.stat().st_size
        assert 64*1024**2 < amount < 128*1024**2, amount
        data = temp / "jobs"
        os.environ.update(TI_WEB="0", TI_DATA_DIR=str(data), TI_ALLOWED_HOSTS=CONTROLLED, TI_MAX_MIB="128")
        os.environ.pop("RENDER", None)
        import app
        import media

        class DiskTransport:
            status = 200
            chunked = False

            def __init__(self, host, **kwargs):
                assert host == CONTROLLED
                self.file = source.open("rb")

            def request(self, method, path, headers):
                assert method == "GET" and path == "/buyuk.mp4"

            def getresponse(self):
                return self

            def getheader(self, name, default=None):
                return {"Content-Type": "video/mp4", "Content-Length": str(amount)}.get(name, default)

            def read1(self, n):
                return self.file.read1(n)

            def close(self):
                self.file.close()

        original = media.PinnedHTTPS
        media.PinnedHTTPS = DiskTransport
        listener.bind(("127.0.0.1", 0))
        address = "http://127.0.0.1:" + str(listener.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(app.app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic()+15
            while not server.started and time.monotonic() < deadline:
                time.sleep(.05)
            assert server.started
            with sync_playwright() as p, p.chromium.launch(channel="chromium") as browser:
                context, page, errors = open_page(browser, address)
                jid = start_job(page, f"https://{CONTROLLED}/buyuk.mp4", "mp4")
                row = page.locator(f'.job[data-job-id="{jid}"]')
                expect(row).to_have_attribute("data-state", "ready", timeout=90000)
                with page.expect_download() as result:
                    row.locator(".download").click()
                output = temp / "kayit.mp4"
                result.value.save_as(output)
                expected = data/jid/"download.mp4"
                assert expected.stat().st_size == output.stat().st_size > 64*1024**2
                with expected.open("rb") as server_file, output.open("rb") as client_file:
                    digest = hashlib.file_digest(client_file, "sha256").hexdigest()
                    assert hashlib.file_digest(server_file, "sha256").hexdigest() == digest
                info = probe(output)
                assert float(info["format"]["duration"]) > 22 and not errors
                print(json.dumps({"sonuc": "geçti", "girdi_bayt": amount, "sha256": digest, "ffprobe": info},
                                 ensure_ascii=False))
                context.close()
        finally:
            server.should_exit = True
            thread.join(20)
            media.PinnedHTTPS = original


if __name__ == "__main__":
    main()
