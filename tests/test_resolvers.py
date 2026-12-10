"""Sayfa yönlendirmesi, güvenli fallback, seçim ve kontrollü ağ doğrulaması."""
from email.message import Message
import json
import subprocess
import time

from fastapi.testclient import TestClient
import pytest

import analysis_broker
from analysis_broker import EgressBroker
from analyzer import AnalysisError, format_entry, normalize_info, yt_find
import app
from jobs import JobStore
from media import Fetcher, MediaError, SelectionRequired, convert, resolve
from providers import GENERAL, provider_for
from resolvers import advanced_candidates, dependencies_setting, resolve_job
from test_app import FakeConnection, fake, sample
from test_jobs import ORIGIN, wait_for


WIKI = "https://commons.wikimedia.org/wiki/File:Kisa.webm"
MEDIA = "https://upload.wikimedia.org/wikipedia/commons/4/41/Kisa.webm"


@pytest.mark.parametrize(("url", "key", "is_page"), [
    ("https://www.nowtv.com.tr/Yeralti/bolum/26", "now", True),
    ("https://www.kanald.com.tr/dizi/bolumler/ornek", "kanald", True),
    ("https://www.startv.com.tr/dizi/ornek", "star", True),
    ("https://www.tv8.com.tr/sayfa", "tv8", True),
    ("https://www.showtv.com.tr/dizi/ornek", "show", True),
    ("https://www.atv.com.tr/ornek", "atv", True),
    ("https://www.trt1.com.tr/ornek", "trt", True),
    ("https://www.exxen.com/tr/ornek", "exxen", True),
    ("https://www.youtube.com/watch?v=abcdefghijk", "youtube", True),
    ("https://www.youtube.com/playlist?list=public", "youtube", False),
    ("https://www.instagram.com/reel/example/", "instagram", True),
    ("https://x.com/ornek/status/1234", "x", True),
    ("https://www.tiktok.com/@ornek/video/1234", "tiktok", True),
    ("https://www.facebook.com/reel/1234", "facebook", True),
    ("https://vimeo.com/1234", "vimeo", True),
    ("https://www.dailymotion.com/video/x1234", "dailymotion", True),
])
def test_provider_dispatch(url, key, is_page):
    provider = provider_for(url)
    assert provider.key == key and provider.is_page(url) == is_page


def test_exact_profile_hosts_and_json_dependencies():
    assert provider_for("https://youtube.com.ornek.example/watch?v=abcdefghijk") is GENERAL
    with pytest.raises(RuntimeError):
        dependencies_setting('{"a.example":["*.example"]}', {"a.example"})
    assert dependencies_setting('{"a.example":["b.example"]}', {"a.example", "b.example"}) == {
        "a.example": frozenset({"b.example"})
    }


def test_yt_dlp_registered_extractor_runs_with_explicit_broker():
    class WikiBroker:
        def __init__(self):
            self.requests = []

        def request(self, url, method):
            self.requests.append((url, method))
            assert url.startswith("https://commons.wikimedia.org/w/api.php?")
            payload = {"query": {"pages": {"9": {"pageid": 9, "title": "File:Kisa.webm",
                "videoinfo": [{"url": MEDIA, "size": 180000, "width": 320, "height": 180,
                               "derivatives": [{"src": MEDIA, "type": 'video/webm; codecs="vp9, opus"',
                                                "width": 320, "height": 180}]}]}}}}
            return {"status": 200, "headers": {"Content-Type": "application/json"},
                    "body": json.dumps(payload).encode()}

    broker = WikiBroker()
    report = yt_find(WIKI, provider_for(WIKI), broker)
    assert broker.requests and all(method == "GET" for _, method in broker.requests)
    assert report["streams"] and report["streams"][0]["url"] == MEDIA


def test_format_id_zero_size_and_protection():
    options = {"url": MEDIA, "format_id": 0, "ext": "webm", "protocol": "https", "height": 720,
               "filesize": 1024, "vcodec": "vp9", "acodec": "opus"}
    assert format_entry(options)["format_id"] == "0"
    assert format_entry(options)["size"] == 1024
    with pytest.raises(AnalysisError, match="DRM_DETECTED"):
        normalize_info({"formats": [{**options, "has_drm": True}]}, provider_for(WIKI))
    with pytest.raises(AnalysisError, match="ACCESS_RESTRICTED"):
        normalize_info({"availability": "needs_auth", "formats": [options]}, provider_for(WIKI))
    with pytest.raises(AnalysisError, match="DOWNLOAD_NOT_OFFERED"):
        normalize_info({"formats": [options]}, provider_for("https://vimeo.com/1234"))


def test_manifest_protocols_only_forward_explicit_https():
    hls = {"url": MEDIA, "manifest_url": "https://upload.wikimedia.org/show.m3u8", "protocol": "m3u8_native"}
    dash = {"url": MEDIA, "manifest_url": "https://upload.wikimedia.org/show.mpd", "protocol": "http_dash_segments"}
    assert format_entry(hls)["kind"] == "hls"
    assert format_entry(dash)["url"].endswith("show.mpd")
    assert format_entry({**dash, "manifest_url": "file:///manifest.mpd"}) is None


def test_upstream_rate_limit_does_not_retry(fake, tmp_path):
    FakeConnection.routes[(fake, "/busy")] = (b"", "text/html", 429)
    fetch = Fetcher({fake}, 2**20)
    with pytest.raises(MediaError) as failure:
        resolve(fetch, f"https://{fake}/busy", tmp_path)
    assert failure.value.code == "UPSTREAM_RATE_LIMIT"
    assert [event["status"] for event in fetch.diagnostics if event["event"] == "http"] == [429]


class ControlledAnalyzer:
    available = {"yt-dlp": True, "playwright": True}

    def __init__(self, report, fail=None):
        self.report, self.fail = report, fail
        self.calls = []

    def allowed(self, fetch, url, provider):
        return fetch.hosts

    def analyze(self, fetch, url, hosts, engine):
        self.calls.append(engine)
        if self.fail and engine == "yt-dlp":
            raise MediaError("Birinci motorun sonucu.", self.fail)
        return self.report


def test_fallback_and_drm_stop_priority(tmp_path):
    scratch = tmp_path / "scan"
    scratch.mkdir()
    hosts = {"commons.wikimedia.org", "upload.wikimedia.org"}

    def static(fetch, url, folder, quality, **kwargs):
        if url == WIKI:
            raise MediaError("Statik seçenek yok.", "SOURCE_NOT_FOUND")
        (folder/"media").write_bytes(b"test")
        return [folder/"media"]

    report = {"streams": [{"url": MEDIA, "kind": "direct", "container": "webm",
                           "height": 180, "format_id": "0"}]}
    fallback = ControlledAnalyzer(report, "SOURCE_NOT_FOUND")
    inputs = resolve_job(static, fallback, Fetcher(hosts, 2**20), WIKI, scratch, 0, "mp4")
    assert fallback.calls == ["yt-dlp", "playwright"] and inputs[0].is_file()

    denied = ControlledAnalyzer(report, "DRM_DETECTED")
    other = tmp_path/"blocked"
    other.mkdir()
    with pytest.raises(MediaError) as denied_error:
        resolve_job(static, denied, Fetcher(hosts, 2**20), WIKI, other, 0, "mp4")
    assert denied_error.value.code == "DRM_DETECTED"
    assert denied.calls == ["yt-dlp"]

    with pytest.raises(MediaError, match="abonelik"):
        resolve_job(static, denied, Fetcher(hosts, 2**20), "https://www.exxen.com/tr/film", other, 0, "mp4")
    assert denied.calls == ["yt-dlp"]


def test_public_variants_and_audio_pair_are_real(fake, sample, tmp_path):
    for name, track in (("one.mp4", "0:v"), ("one.m4a", "0:a")):
        path = tmp_path/name
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(sample), "-map", track, "-c", "copy", str(path)],
                       check=True)
        mime = "audio/mp4" if name.endswith("m4a") else "video/mp4"
        FakeConnection.routes[(fake, "/"+name)] = (path.read_bytes(), mime)
    streams = [
        {"url": f"https://{fake}/one.mp4", "kind": "direct", "container": "mp4", "format_id": "0",
         "video": True, "audio": False, "height": 180, "size": (tmp_path/"one.mp4").stat().st_size},
        {"url": f"https://{fake}/one.m4a", "kind": "direct", "container": "m4a", "format_id": "a",
         "video": False, "audio": True, "language": "tr", "approximate": (tmp_path/"one.m4a").stat().st_size},
    ]
    public = advanced_candidates(Fetcher({fake}, 4*2**20), WIKI, "yt-dlp",
                                 {"streams": streams}, {fake}, "mp4")[0].public(1)
    assert "https://" not in json.dumps(public)
    selected, = public["variants"]
    assert selected["format_id"] == "0+a" and selected["audio_track"] == "tr"
    assert selected["audio_available"] and selected["estimated_size"] and selected["size_is_estimate"]

    def source(fetch, url, folder, quality, **kwargs):
        if url == WIKI:
            raise MediaError("Statik seçenek yok.", "SOURCE_NOT_FOUND")
        return resolve(fetch, url, folder, quality, **kwargs)

    job_folder = tmp_path/"job"
    job_folder.mkdir()
    fetch = Fetcher({fake, "commons.wikimedia.org"}, 4*2**20)
    inputs = resolve_job(source, ControlledAnalyzer({"streams": streams}), fetch, WIKI, job_folder, 0, "mp4",
                         public["source_id"], selected["variant_id"])
    assert len(inputs) == 2
    _, report = convert(inputs, job_folder, "mp4", 4*2**20)
    assert report["audio"] == "aac" and report["video"] == "h264" and report["duration"] > 1.9


def test_broker_permit_method_quota_and_redirect(monkeypatch):
    class Reply:
        status = 302
        chunked = False
        headers = Message()
        headers["Location"] = "https://baska.example/son"
        headers["Content-Length"] = "0"

        def getheader(self, name, default=None):
            return self.headers.get(name, default)

        def getheaders(self):
            return self.headers.items()

        def close(self):
            pass

    class Pin:
        def __init__(self, host, **kwargs):
            assert host == "medya.example"

        def request(self, method, path, headers):
            assert not set(headers) & {"Cookie", "Authorization", "Referer"}

        def getresponse(self):
            return Reply()

        def close(self):
            pass

    monkeypatch.setattr(analysis_broker, "PinnedHTTPS", Pin)
    monkeypatch.setattr(analysis_broker, "MAX_REQUESTS", 3)
    broker = EgressBroker("unused")
    target = "https://medya.example/video"
    assert broker.handle({"url": target, "method": "GET", "permit": "yok"})["error"] == "PERMIT_EXPIRED"
    with broker.allow({"medya.example"}, time.monotonic()+4, lambda: False) as permit:
        request = {"url": target, "method": "GET", "permit": permit, "headers": {"Cookie": "gizli"}}
        assert broker.handle({**request, "method": "POST"})["error"] == "METHOD_BLOCKED"
        assert broker.handle({**request, "url": "https://127.0.0.1/video"})["error"] == "INVALID_URL"
        assert broker.handle(request)["error"] == "HOST_NOT_ALLOWED"
        assert broker.handle(request)["error"] == "HOST_NOT_ALLOWED"
        assert broker.handle(request)["error"] == "ANALYSIS_LIMIT"
    assert broker.handle(request)["error"] == "PERMIT_EXPIRED"


def test_manifest_variant_ui_contract(fake, sample, tmp_path, monkeypatch):
    for name in ("ilk", "ikinci"):
        path = tmp_path/name
        path.mkdir()
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(sample), "-c", "copy",
                        "-hls_time", "1", "-hls_playlist_type", "vod", "index.m3u8"], cwd=path, check=True)
        for piece in path.iterdir():
            FakeConnection.routes[(fake, f"/{name}/{piece.name}")] = (
                piece.read_bytes(), "application/vnd.apple.mpegurl" if piece.suffix == ".m3u8" else "video/mp2t")
    FakeConnection.routes[(fake, "/master.m3u8")] = (
        b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=145000,RESOLUTION=320x180\nilk/index.m3u8\n"
        b"#EXT-X-STREAM-INF:BANDWIDTH=100000,RESOLUTION=320x180\nikinci/index.m3u8\n",
        "application/vnd.apple.mpegurl",
    )
    store = JobStore(tmp_path/"jobs", {fake}, app.LIMIT)
    monkeypatch.setattr(app, "STORE", store)
    c = TestClient(app.app)
    try:
        submitted = c.post("/api/jobs", headers=ORIGIN, json={
            "url": f"https://{fake}/master.m3u8", "permitted": True, "show_options": True,
        })
        jid = submitted.json()["id"]
        current = wait_for(c, jid, "awaiting_selection")
        candidate, = current["candidates"]
        assert len(candidate["variants"]) == 2
        selection = {"source_id": candidate["source_id"], "variant_id": candidate["variants"][1]["variant_id"]}
        FakeConnection.routes[(fake, "/ilk/index.m3u8")] = (b"", "text/plain", 403)
        assert c.post(f"/api/jobs/{jid}/select", json=selection, headers=ORIGIN).status_code == 202
        ready = wait_for(c, jid, "ready")
        assert ready["actual_quality"] == 180 and ready["elapsed_seconds"] >= 0
    finally:
        store.shutdown()
