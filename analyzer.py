"""Linux'ta ağ arayüzü olmayan süreçte çalışan sayfa çözümleyicileri."""
from io import BytesIO
import base64
import math
import os
from pathlib import Path
import re
import socket
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import Request as UrlRequest

from analysis_broker import REDIRECTS
from media import Fetcher, MediaError, display_text, source_kind
from providers import BY_HOST, GENERAL, blocked_page_path, provider_for
from resolver_wire import UnixService, exchange


def network_isolated():
    if os.name != "posix" or os.geteuid() == 0:
        return False
    try:
        return {name for _, name in socket.if_nameindex()} == {"lo"}
    except OSError:
        return False


class AnalysisError(Exception):
    def __init__(self, code):
        self.code = code


HARD_DENIAL = re.compile(
    r"(?i)\b(?:private video|login required|sign in to (?:confirm|view|watch)|log in to (?:view|watch)|"
    r"not available in your (?:country|region)|age.restricted|subscribers.only|premium.only|members.only|"
    r"verify (?:that )?you are (?:a )?human|captcha|access denied|permission denied|"
    r"oturum aç|erişim engellendi|abone olmanız gerekir|bölgenizde kullanılamıyor)\b"
)
DRM_MESSAGE = re.compile(r"(?i)\b(?:drm.protected|digital rights management|widevine|playready)\b")


def clean_number(value, maximum):
    if type(value) in (int, float) and math.isfinite(value) and 0 < value <= maximum:
        return int(value)
    return None


MEDIA_EXTS = {"mp4", "m4v", "mov", "webm", "mkv", "ogv", "ogg", "mp3", "m4a", "aac", "wav", "flac"}


def format_entry(row):
    if not isinstance(row, dict) or row.get("has_drm") or row.get("is_drm"):
        return None
    remote = row.get("url")
    protocol = row.get("protocol", "")
    ext = row.get("ext", "")
    if protocol in ("m3u8", "m3u8_native"):
        kind = "hls"
        remote = row.get("manifest_url") or remote
    elif protocol == "http_dash_segments" and row.get("manifest_url"):
        kind = "dash"
        remote = row["manifest_url"]
    elif protocol in ("http", "https", "") and ext in MEDIA_EXTS:
        kind = "direct"
    else:
        return None
    if not isinstance(remote, str):
        return None
    try:
        url = Fetcher.validate_url(remote).geturl()
    except MediaError:
        return None
    video = row.get("vcodec")
    audio = row.get("acodec")
    format_id = row.get("format_id")
    return {
        "url": url, "kind": kind, "container": ext if ext in MEDIA_EXTS else None,
        "format_id": display_text(str(format_id), 60) if type(format_id) in (str, int) else "",
        "video": video != "none" if isinstance(video, str) else None,
        "audio": audio != "none" if isinstance(audio, str) else None,
        "height": clean_number(row.get("height"), 8192),
        "width": clean_number(row.get("width"), 8192),
        "size": clean_number(row.get("filesize"), 2**40),
        "approximate": clean_number(row.get("filesize_approx"), 2**40),
        "bitrate": clean_number(row.get("tbr"), 2_000_000),
        "language": display_text(row.get("language"), 25),
    }


def normalize_info(info, provider):
    if not isinstance(info, dict) or info.get("_type") in {"playlist", "multi_video", "url", "url_transparent"}:
        raise AnalysisError("SOURCE_NOT_FOUND")
    if info.get("availability") in {"private", "premium_only", "subscriber_only", "needs_auth"}:
        raise AnalysisError("ACCESS_RESTRICTED")
    if info.get("has_drm") or info.get("is_drm"):
        raise AnalysisError("DRM_DETECTED")
    if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
        raise AnalysisError("FORMAT_UNSUPPORTED")
    rows = info.get("formats")
    if not isinstance(rows, list):
        rows = [info]
    rows = [row for row in rows[-160:] if isinstance(row, dict)]
    if provider.policy == "explicit_download":
        # Vimeo kaynak kaydı yalnızca sağlayıcının download_config yanıtından gelirse kabul edilir.
        # Upstream sürümde bu kayıtlar has_drm veya ayrı ses/video oynatma biçimi olamaz.
        rows = [row for row in rows if row.get("format_id") == "Original"
                and row.get("quality") == 1 and row.get("protocol", "https") in {"https", "http"}]
        if not rows:
            raise AnalysisError("DOWNLOAD_NOT_OFFERED")
    entries = [entry for row in rows if (entry := format_entry(row))]
    if not entries:
        raise AnalysisError("DRM_DETECTED" if any(row.get("has_drm") or row.get("is_drm") for row in rows)
                            else "SOURCE_NOT_FOUND")
    return {"title": display_text(info.get("title")), "streams": entries[-48:]}


def lower_headers(response):
    return {name.lower(): value for name, value in response["headers"].items()}


class BrokerClient:
    def __init__(self, path, permit):
        self.path, self.permit = path, permit

    def request(self, url, method="GET", *, sample=False):
        try:
            response = exchange(self.path, {"permit": self.permit, "url": url, "method": method, "sample": sample}, 8)
        except (OSError, ValueError):
            raise AnalysisError("ANALYZER_UNAVAILABLE") from None
        if "error" in response:
            raise AnalysisError(response["error"])
        response["body"] = base64.b64decode(response["body"], validate=True)
        return response


def yt_find(url, provider, broker):
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor import gen_extractor_classes
    from yt_dlp.networking import Request, Response
    from yt_dlp.networking.exceptions import HTTPError, RequestError
    from yt_dlp.utils import DownloadError

    enabled = [item for item in gen_extractor_classes() if item.ie_key() in provider.extractors]
    matching = next((item for item in enabled if item.suitable(url)), None)
    if not matching:
        raise AnalysisError("SOURCE_NOT_FOUND")
    signals = set()

    class Logger:
        def debug(self, message):
            pass

        def warning(self, message):
            if DRM_MESSAGE.search(message):
                signals.add("DRM_DETECTED")
            elif HARD_DENIAL.search(message):
                signals.add("ACCESS_RESTRICTED")

        error = warning

    class BrokerYoutubeDL(YoutubeDL):
        def urlopen(self, request):
            if isinstance(request, str):
                request = Request(request)
            if isinstance(request, UrlRequest):
                headers = dict(request.header_items())
                request = Request(request.full_url, request.data, headers=headers, method=request.get_method())
            sensitive = {"authorization", "proxy-authorization", "cookie"} & {key.lower() for key in request.headers}
            if request.method not in ("GET", "HEAD") or request.data or sensitive or request.extensions.get("impersonate"):
                if sensitive:
                    signals.add("ACCESS_RESTRICTED")
                raise RequestError("Bu analizde yalnız GET ve HEAD kullanılabilir.")
            current = request.url
            for _ in range(5):
                if blocked_page_path(current):
                    signals.add("ACCESS_RESTRICTED")
                    raise RequestError("Erişim sayfası algılandı.")
                try:
                    result = broker.request(current, request.method)
                except AnalysisError as error:
                    signals.add(error.code)
                    raise RequestError("Ağ ilkesi isteği reddetti.") from None
                status = result["status"]
                if status in (401, 402, 403, 451):
                    signals.add("ACCESS_RESTRICTED")
                headers = lower_headers(result)
                if status in REDIRECTS and headers.get("location"):
                    current = urljoin(current, headers["location"])
                    continue
                response = Response(BytesIO(result["body"]), current, headers, status)
                if not 200 <= status < 300:
                    raise HTTPError(response)
                return response
            raise RequestError("Yönlendirme sınırı aşıldı.")

    opts = {
        "quiet": True, "logger": Logger(), "skip_download": True, "noplaylist": True,
        "cachedir": False, "allowed_extractors": [re.escape(item.IE_NAME) for item in enabled],
        "js_runtimes": {}, "remote_components": [], "retries": 0, "extractor_retries": 0,
        "allowed_protocols": ("https",), "enable_file_urls": False, "allow_unplayable_formats": False,
        "socket_timeout": 6, "check_formats": False, "ignore_no_formats_error": False,
    }
    try:
        with BrokerYoutubeDL(opts) as downloader:
            data = downloader.extract_info(url, download=False, ie_key=matching.ie_key())
    except (DownloadError, RequestError):
        for code in ("DRM_DETECTED", "ACCESS_RESTRICTED", "UPSTREAM_RATE_LIMIT", "HOST_NOT_ALLOWED",
                     "ANALYZER_UNAVAILABLE"):
            if code in signals:
                raise AnalysisError(code) from None
        raise AnalysisError("SOURCE_NOT_FOUND") from None
    return normalize_info(data, provider)


def browser_launch(playwright):
    # Taklit, eklenti, kullanıcı profili, özel çerez, lisans modülü veya ağ vekili eklenmez.
    return playwright.chromium.launch(channel="chromium", chromium_sandbox=True, headless=True,
                                      timeout=10000, args=["--disable-background-networking", "--disable-quic"])


def browser_find(url, provider, broker, limit=9):
    from playwright.sync_api import TimeoutError as BrowserTimeout, Error as BrowserError, sync_playwright

    if provider.policy != "public":
        raise AnalysisError("DOWNLOAD_NOT_OFFERED")
    streams = {}
    signals = set()
    first_navigation = True
    deadline = time.monotonic()+limit
    visited_samples = set()
    sample_sources = set()

    def record(address, response):
        if response["status"] != 200:
            return
        mime = lower_headers(response).get("content-type", "").split(";", 1)[0].lower()
        body = response["body"]
        kind = source_kind(body, mime)
        if kind in {"hls", "dash"} and (
            re.search(rb"(?i)(?:ContentProtection|cenc:pssh|<pssh)", body) or
            any(line.startswith(b"#EXT-X-KEY") and not re.search(rb"(?:^|[:,])METHOD=NONE(?:,|$)", line)
                for line in body.splitlines())
        ):
            signals.add("DRM_DETECTED")
            return
        suffix = urlsplit(address).path.lower()
        if suffix.endswith((".ts", ".m4s", ".cmfa", ".cmfv")):
            return
        if kind in {"hls", "dash", "direct"} and len(streams) < 12:
            streams[address] = {"url": address, "kind": kind, "format_id": f"akış-{len(streams)+1}",
                                "video": (False if mime.startswith("audio/") else None),
                                "audio": (True if mime.startswith("audio/") else None)}

    def route_request(route):
        nonlocal first_navigation
        request = route.request
        address = request.url
        requested_provider = provider_for(address)
        if (time.monotonic() > deadline or request.method not in ("GET", "HEAD")
                or requested_provider.policy != "public" or blocked_page_path(address)
                or request.resource_type in {"font", "image", "eventsource", "websocket", "ping"}):
            if request.is_navigation_request() and (blocked_page_path(address) or requested_provider.policy == "subscription"):
                signals.add("ACCESS_RESTRICTED")
            route.abort()
            return
        try:
            frame_host = provider_for(request.frame.url)
        except BrowserError:
            frame_host = GENERAL
        if frame_host.policy != "public":
            route.abort()
            return
        sample = request.resource_type == "media"
        if sample and address in visited_samples:
            route.abort()
            return
        try:
            response = broker.request(address, request.method, sample=sample)
            if first_navigation and request.is_navigation_request() and response["status"] not in REDIRECTS:
                first_navigation = False
                if response["status"] in {401, 402, 403, 451}:
                    signals.add("ACCESS_RESTRICTED")
            if sample:
                visited_samples.add(address)
            record(address, response)
            if sample and response["status"] == 200:
                route.abort()
            else:
                route.fulfill(status=response["status"], headers=response["headers"], body=response["body"])
        except AnalysisError as error:
            if error.code == "UPSTREAM_RATE_LIMIT" or (request.is_navigation_request() and first_navigation):
                signals.add(error.code)
            route.abort()

    title = ""
    try:
        with sync_playwright() as playwright, browser_launch(playwright) as browser:
            context = browser.new_context(accept_downloads=False, service_workers="block")
            context.route("**/*", route_request)
            context.route_web_socket("**/*", lambda ws: ws.close())
            page = context.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=6000)
                title = page.title()
                if blocked_page_path(page.url) or HARD_DENIAL.search(title):
                    signals.add("ACCESS_RESTRICTED")
                if not streams and not signals:
                    play = page.get_by_role("button", name=re.compile(r"^(?:play(?: video)?|oynat|videoyu oynat)$", re.I))
                    if play.count() == 1:
                        try:
                            play.click(timeout=650, no_wait_after=True)
                        except BrowserTimeout:
                            pass
                while not signals and time.monotonic() < deadline:
                    page.wait_for_timeout(200)
                    for address in page.locator("video, audio, video source, audio source").evaluate_all(
                        "items => items.slice(0, 10).map(e => e.currentSrc || e.src).filter(Boolean)"
                    ):
                        if isinstance(address, str) and address.startswith("https://"):
                            sample_sources.add(address)
                    if streams or sample_sources:
                        break
            except (BrowserTimeout, BrowserError):
                pass
            for address in sorted(sample_sources - visited_samples)[:8]:
                if signals or time.monotonic() > deadline:
                    break
                try:
                    record(address, broker.request(address, sample=True))
                except AnalysisError as error:
                    if error.code == "UPSTREAM_RATE_LIMIT":
                        signals.add(error.code)
                    continue
            context.close()
    except BrowserError:
        raise AnalysisError("BROWSER_UNAVAILABLE") from None
    for code in ("DRM_DETECTED", "ACCESS_RESTRICTED", "UPSTREAM_RATE_LIMIT", "HOST_NOT_ALLOWED",
                 "ANALYSIS_LIMIT", "ANALYZER_UNAVAILABLE"):
        if code in signals:
            raise AnalysisError(code)
    if not streams:
        raise AnalysisError("SOURCE_NOT_FOUND")
    return {"title": display_text(title), "streams": list(streams.values())}


def main():
    if not network_isolated():
        raise SystemExit("Çözümleyici yalnızca root olmayan, ağ arayüzü bulunmayan Linux işçisinde çalışır.")
    analyzer_path = Path(os.environ.get("TI_ANALYZER_SOCKET", "/run/ti-analyzer/worker.sock"))
    egress_path = Path(os.environ.get("TI_EGRESS_SOCKET", "/run/ti-egress/broker.sock"))
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright, browser_launch(playwright):
            browser_ready = True
    except Exception:
        browser_ready = False
    from yt_dlp.version import __version__

    def handle(request):
        if request.get("action") == "status":
            return {"network": "none", "yt_dlp": __version__, "playwright": browser_ready}
        try:
            url = Fetcher.validate_url(request.get("url", "")).geturl()
            provider = BY_HOST.get(urlsplit(url).hostname, GENERAL)
            if provider.policy == "subscription" or not provider.is_page(url) or blocked_page_path(url):
                raise AnalysisError("ACCESS_RESTRICTED")
            engine = request.get("action")
            token = request.get("permit")
            if type(token) is not str or len(token) > 48:
                raise AnalysisError("ANALYZER_UNAVAILABLE")
            client = BrokerClient(egress_path, token)
            if engine == "yt-dlp":
                return yt_find(url, provider, client)
            if engine == "playwright" and browser_ready:
                return browser_find(url, provider, client)
            raise AnalysisError("BROWSER_UNAVAILABLE")
        except AnalysisError as error:
            return {"error": error.code}
        except Exception:
            return {"error": "ANALYZER_UNAVAILABLE"}

    with UnixService(analyzer_path, handle, timeout=5) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
