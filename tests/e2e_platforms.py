"""Kamuya açık indirme bağlantısı ve lisansı olan normal sayfalardan gerçek Chromium kaydı."""
import argparse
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

from e2e_browser import open_page, probe, start_job


WIKI_CLIP = "https://commons.wikimedia.org/wiki/File:Big_Buck_Bunny_8_seconds_bird_clip.ogv"
WIKI_LONG = "https://commons.wikimedia.org/wiki/File:Big_Buck_Bunny_medium.ogv"
ARCHIVE = "https://archive.org/details/BigBuckBunny_124"
HOSTS = "commons.wikimedia.org,upload.wikimedia.org,archive.org,dn710604.ca.archive.org"
ATTRIBUTION = "(c) copyright Blender Foundation | www.bigbuckbunny.org · CC BY 3.0"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def exercise(page, root, temp, item):
    platform, url, fmt, minimum_seconds, minimum_bytes = item
    jid = start_job(page, url, fmt)
    row = page.locator(f'.job[data-job-id="{jid}"]')
    page.wait_for_function(
        """id => ['awaiting_selection', 'ready', 'failed'].includes(
        document.querySelector('.job[data-job-id="' + id + '"]')?.dataset.state)""",
        arg=jid, timeout=90000,
    )
    state = page.request.get(f"/api/jobs/{jid}").json()
    if state["state"] == "awaiting_selection":
        if url == WIKI_CLIP:
            preferred = [option for option in state["candidates"] if any(
                variant.get("height") == 480 for variant in option.get("variants", ()))]
        else:
            preferred = [option for option in state["candidates"] if option["discovery_method"] == "download_link"
                         and (url != ARCHIVE or any(variant.get("container") == "mp4"
                                                    for variant in option.get("variants", ())))]
        if not preferred:
            return {"platform": platform, "sayfa": url, "sonuc": "başarısız", "kod": "TERCIH_YOK"}
        candidate = preferred[0]
        form = row.locator("[data-select]")
        form.locator("select").first.select_option(candidate["source_id"])
        form.get_by_role("button", name="Seçimi onayla").click()
        page.wait_for_function(
            """id => ['ready', 'failed'].includes(
            document.querySelector('.job[data-job-id="' + id + '"]')?.dataset.state)""",
            arg=jid, timeout=300000,
        )
        state = page.request.get(f"/api/jobs/{jid}").json()
    if state["state"] != "ready":
        return {"platform": platform, "sayfa": url, "sonuc": "başarısız", "kod": state.get("error_code"),
                "mesaj": state.get("safe_message")}
    link = row.locator(".download")
    expect(link).to_have_attribute("href", f"/api/jobs/{jid}/file")
    with page.expect_download(timeout=90000) as result:
        link.click()
    output = temp / f"kayit-{jid}.{fmt}"
    result.value.save_as(output)
    assert result.value.failure() is None
    expected = root / jid / f"download.{fmt}"
    assert output.stat().st_size == expected.stat().st_size > minimum_bytes, (
        platform, output.stat().st_size, expected.stat().st_size,
    )
    assert digest(output) == digest(expected)
    analysis = probe(output)
    assert float(analysis["format"]["duration"]) > minimum_seconds
    assert {stream["codec_type"] for stream in analysis["streams"]} >= {"video", "audio"}
    report = page.request.get(f"/api/jobs/{jid}/diagnostics").json()
    assert any(event.get("event") == "resolver" for event in report["olaylar"])
    return {"platform": platform, "sayfa": url, "sonuc": "geçti", "bicim": fmt,
            "bayt": output.stat().st_size, "sha256": digest(output), "ffprobe": analysis,
            "motor": next(event["engine"] for event in report["olaylar"] if event["event"] == "resolver"),
            "kaynak": ATTRIBUTION}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uzun", action="store_true", help="Yaklaşık 10 dakika, 64 MiB üzeri örneği de kaydet.")
    parser.add_argument("--rapor", type=Path)
    args = parser.parse_args()
    cases = [("Wikimedia Commons", WIKI_CLIP, "mp4", 6, 30_000),
             ("Internet Archive", ARCHIVE, "mp4", 590, 55_000_000)]
    if args.uzun:
        cases.append(("Wikimedia Commons · uzun örnek", WIKI_LONG, "mkv", 590, 64*1024**2))
    with tempfile.TemporaryDirectory(prefix="ti-platform-") as path, socket.socket() as listener:
        temp = Path(path)
        root = temp / "jobs"
        os.environ.update(TI_WEB="0", TI_DATA_DIR=str(root), TI_ALLOWED_HOSTS=HOSTS,
                          TI_MAX_MIB="192", TI_STAGE_SECONDS="300")
        os.environ.pop("RENDER", None)
        import app

        listener.bind(("127.0.0.1", 0))
        url = "http://127.0.0.1:" + str(listener.getsockname()[1])
        local = uvicorn.Server(uvicorn.Config(app.app, log_level="error", access_log=False))
        thread = threading.Thread(target=local.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic()+15
            while not local.started and time.monotonic() < deadline:
                time.sleep(.05)
            assert local.started, "Yerel test sunucusu başlamadı."
            with sync_playwright() as tools, tools.chromium.launch(channel="chromium") as browser:
                context, page, errors = open_page(browser, url)
                results = [exercise(page, root, temp, item) for item in cases]
                assert not errors, errors
                report = {"chromium": browser.version, "testler": results}
                context.close()
            data = json.dumps(report, ensure_ascii=False, indent=2)
            if args.rapor:
                args.rapor.parent.mkdir(parents=True, exist_ok=True)
                args.rapor.write_text(data + "\n", encoding="utf-8")
            print(data)
            return 0 if all(result["sonuc"] == "geçti" for result in results) else 1
        finally:
            local.should_exit = True
            thread.join(20)


if __name__ == "__main__":
    raise SystemExit(main())
