"""Başvuru, seçim ve indirme sınırlarını birleştiren çözümleyici zinciri."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import socket
import time
from urllib.parse import urlsplit

from analysis_broker import EgressBroker
from media import AUDIO_FORMATS, MediaError, MediaSource, SelectionRequired, display_text, ensure_active
from providers import blocked_page_path, provider_for
from resolver_wire import exchange, read_frame, write_frame, REQUEST_LIMIT


ID_KEY = secrets.token_bytes(32)
SAFE_FALLBACK = {"SOURCE_NOT_FOUND", "FORMAT_UNSUPPORTED", "MEDIA_INVALID", "HOST_NOT_ALLOWED",
                 "ANALYZER_UNAVAILABLE", "BROWSER_UNAVAILABLE", "ANALYSIS_LIMIT", "INVALID_URL"}
ERRORS = {
    "ANALYZER_UNAVAILABLE": "Bu kurulumda ağ yalıtımlı sayfa çözümleyicisi erişilebilir değil.",
    "BROWSER_UNAVAILABLE": "Ağ yalıtımlı Chromium işçisi bu kurulumda hazır değil.",
    "SOURCE_NOT_FOUND": "Sayfada indirilebilir bir medya dosyası bulunamadı.",
    "HOST_NOT_ALLOWED": "Sayfanın medya veya oynatıcı alan adı bu kurulumda izinli değil.",
    "DOWNLOAD_NOT_OFFERED": "Sağlayıcı herkese açık bir indirme dosyası sunmadı.",
    "ACCESS_RESTRICTED": "Bu içerik giriş, abonelik veya sağlayıcı izni gerektiriyor. Sağlayıcının resmî sayfasını kullan.",
    "DRM_DETECTED": "Medya şifreli veya DRM korumalı. Dosya hazırlanamadı.",
    "ANALYSIS_LIMIT": "Sayfa ayrılan süre veya veri bütçesi içinde çözümlenemedi.",
    "UPSTREAM_RATE_LIMIT": "Kaynak geçici istek sınırı uyguladı. Daha sonra tekrar dene.",
    "FORMAT_UNSUPPORTED": "Sayfada desteklenen, tamamlanmış bir medya akışı bulunamadı.",
}


def opaque_id(*parts):
    raw = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.blake2b(raw, key=ID_KEY, digest_size=16).hexdigest()


def resolver_error(code):
    return MediaError(ERRORS.get(code, ERRORS["SOURCE_NOT_FOUND"]), code if code in ERRORS else "SOURCE_NOT_FOUND")


def positive_int(value, maximum):
    return value if type(value) is int and 0 < value <= maximum else None


@dataclass(frozen=True)
class Stream:
    url: str
    kind: str
    format_id: str
    container: str | None
    video: bool | None
    audio: bool | None
    height: int | None
    width: int | None
    size: int | None
    estimate: int | None
    bitrate: int | None
    language: str

    @classmethod
    def from_report(cls, fetch, row, hosts):
        if not isinstance(row, dict) or row.get("kind") not in {"direct", "hls", "dash"}:
            return None
        remote = row.get("url")
        if not isinstance(remote, str):
            return None
        try:
            parsed = fetch.check(remote)
            if parsed.hostname not in hosts or blocked_page_path(parsed.geturl()):
                return None
        except MediaError:
            return None
        container = row.get("container")
        if container not in ("mp4", "m4v", "mov", "webm", "mkv", "ogv", "ogg", "m4a", "aac", "wav", "flac", "mp3"):
            container = None
        return cls(parsed.geturl(), row["kind"], display_text(row.get("format_id"), 60), container,
                   row["video"] if type(row.get("video")) is bool else None,
                   row["audio"] if type(row.get("audio")) is bool else None,
                   positive_int(row.get("height"), 8192), positive_int(row.get("width"), 8192),
                   positive_int(row.get("size"), 2**40), positive_int(row.get("approximate"), 2**40),
                   positive_int(row.get("bitrate"), 2_000_000), display_text(row.get("language"), 25))


@dataclass(frozen=True)
class Variant:
    id: str
    primary: Stream
    sound: Stream | None = None

    @property
    def parts(self):
        return (self.primary, self.sound) if self.sound else (self.primary,)

    @property
    def known_bytes(self):
        return sum(item.size or 0 for item in self.parts) if all(item.size for item in self.parts) else None

    def public(self):
        actual = self.known_bytes
        estimate = sum(item.size or item.estimate or 0 for item in self.parts)
        if not all(item.size or item.estimate for item in self.parts):
            estimate = None
        return {
            "variant_id": self.id, "format_id": "+".join(item.format_id for item in self.parts if item.format_id),
            "protocol": self.primary.kind, "container": self.primary.container,
            "height": self.primary.height, "width": self.primary.width,
            "video_available": self.primary.video, "audio_available": True if self.sound else self.primary.audio,
            "audio_track": (self.sound or self.primary).language or None,
            "bitrate": self.primary.bitrate, "estimated_size": actual or estimate,
            "size_is_estimate": bool(estimate and actual is None),
        }


@dataclass(frozen=True)
class Candidate:
    source_id: str
    title: str
    engine: str
    variants: tuple

    def public(self, index):
        return {
            "source_id": self.source_id, "title": self.title or f"Medya {index}",
            "protocol": self.variants[0].primary.kind, "discovery_method": self.engine,
            "validation_status": "engine_reported", "variants": [item.public() for item in self.variants],
        }


def make_variants(source_id, rows, audio_only, limit):
    standalone_audio = sorted((row for row in rows if row.kind == "direct" and row.audio is True
                               and row.video is False), key=lambda row: row.bitrate or 0, reverse=True)
    sounds = {}
    for row in standalone_audio:
        sounds.setdefault(row.language, row)
    result = {}
    for index, row in enumerate(rows):
        if (audio_only and row.audio is False) or (not audio_only and row.video is False):
            continue
        if not audio_only and row.video is True and row.audio is False and row.kind == "direct" and standalone_audio:
            paths = tuple(sounds.values())[:4]
        else:
            paths = (None,)
        for sound in paths:
            id_ = opaque_id(source_id, row.format_id or index, row.kind, row.height, row.container,
                            sound.format_id if sound else None, sound.language if sound else None)
            option = Variant(id_, row, sound)
            if sum(item.size or 0 for item in option.parts) <= limit:
                result.setdefault(id_, option)
    return tuple(result.values())


def advanced_candidates(fetch, page_url, engine, report, hosts, output_format):
    raw = report.get("streams")
    if not isinstance(raw, list):
        raise resolver_error("SOURCE_NOT_FOUND")
    rows = [stream for row in raw[:48] if (stream := Stream.from_report(fetch, row, hosts))]
    if not rows:
        raise resolver_error("HOST_NOT_ALLOWED" if raw else "SOURCE_NOT_FOUND")
    # Tarayıcıda aynı sayfaya ait birden fazla video olabilir. Bu akışlar birleştirilmez.
    if engine == "playwright":
        groups = [(urlsplit(row.url).hostname, urlsplit(row.url).path, row) for row in rows]
        groups = [(opaque_id(page_url, engine, host, path), (row,)) for host, path, row in groups]
    else:
        deduplicated = {}
        for row in rows:
            # Tek master manifestteki bildirimler eski HLS/DASH motoruna verilir.
            deduplicated.setdefault(row.url if row.kind != "direct" else (row.url, row.format_id), row)
        groups = [(opaque_id(page_url, engine), tuple(deduplicated.values()))]
    candidates = []
    for source_id, group in groups:
        variants = make_variants(source_id, group, output_format in AUDIO_FORMATS, fetch.limit - fetch.total)
        if variants:
            candidates.append(Candidate(source_id, display_text(report.get("title")), engine, variants[:32]))
    if not candidates:
        if any(row.size and row.size > fetch.limit-fetch.total for row in rows):
            raise MediaError("Akışlar bu kurulumun dosya boyutu sınırını aşıyor.", "SIZE_LIMIT")
        raise resolver_error("FORMAT_UNSUPPORTED")
    return candidates


class IsolatedAnalyzer:
    def __init__(self, worker_socket, egress_socket, dependencies=None):
        self.worker_socket = Path(worker_socket)
        self.egress = EgressBroker(egress_socket)
        self.dependencies = dependencies or {}
        self.available = {}

    def start(self):
        self.egress.start()
        try:
            state = exchange(self.worker_socket, {"action": "status"}, 1)
        except (OSError, ValueError):
            return
        if state.get("network") == "none" and isinstance(state.get("yt_dlp"), str):
            self.available = {"yt-dlp": True, "playwright": state.get("playwright") is True}

    def close(self):
        self.available = {}
        self.egress.close()

    def allowed(self, fetch, url, provider):
        root = urlsplit(url).hostname
        return fetch.hosts.intersection({root, *provider.hosts, *provider.assets, *self.dependencies.get(root, ())})

    def analyze(self, fetch, url, hosts, engine):
        expires = min(fetch.deadline, time.monotonic()+25)
        with self.egress.allow(hosts, expires, fetch.cancelled) as permit:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                try:
                    connection.settimeout(1)
                    connection.connect(str(self.worker_socket))
                    write_frame(connection, {"action": engine, "url": url, "permit": permit}, REQUEST_LIMIT)
                    # Okumaya başlamadan iptal/süreyi izle. Yerel servis sınırlı boyutta bir arabellek döndürür.
                    while not select.select([connection], [], [], .2)[0]:
                        ensure_active(fetch.cancelled, expires)
                    result = read_frame(connection)
                except (OSError, ValueError):
                    raise resolver_error("ANALYZER_UNAVAILABLE") from None
        if "error" in result:
            raise resolver_error(result["error"])
        return result


def dependencies_setting(raw, hosts):
    entries = {}
    if not raw:
        return entries
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or len(value) > 32:
            raise ValueError()
        for root, children in value.items():
            if root not in hosts or not isinstance(children, list) or len(children) > 24:
                raise ValueError()
            if any(not isinstance(child, str) or child not in hosts for child in children):
                raise ValueError()
            entries[root] = frozenset(children)
    except (ValueError, TypeError):
        raise RuntimeError("CONFIG_ERROR: TI_PAGE_ASSETS tam izinli alan adlarıyla bir JSON nesnesi olmalı.") from None
    return entries


def isolated_from_environment(hosts):
    worker = os.getenv("TI_ANALYZER_SOCKET")
    broker = os.getenv("TI_EGRESS_SOCKET")
    if not (worker or broker):
        return None
    if os.name != "posix" or not worker or not broker or not Path(worker).is_absolute() or not Path(broker).is_absolute() or worker == broker:
        raise RuntimeError("CONFIG_ERROR: İzole işçi iki ayrı Linux Unix soketi gerektirir.")
    return IsolatedAnalyzer(worker, broker, dependencies_setting(os.getenv("TI_PAGE_ASSETS"), hosts))


def fetch_variant(static, fetch, folder, quality, hosts, engine, variant):
    fetch.event(event="source_selected", engine=engine, protocol=variant.primary.kind)
    paths = []
    fetch.uncertain_total = len(variant.parts) > 1
    original_hosts = fetch.hosts
    try:
        fetch.hosts = hosts
        for index, part in enumerate(variant.parts):
            inner = folder / f"{engine}-{index}"
            inner.mkdir(exist_ok=True)
            paths.extend(static(fetch, part.url, inner, quality, media_only=True))
        return paths
    finally:
        fetch.hosts = original_hosts


def chosen_variant(candidate, variant_id, quality, audio_only):
    if variant_id:
        variant = next((row for row in candidate.variants if row.id == variant_id), None)
        if variant is None:
            raise MediaError("Seçilen biçim güncellendi. Bağlantıyı yeniden hazırla.", "SOURCE_NOT_FOUND")
        return variant
    options = candidate.variants
    if audio_only:
        return max(options, key=lambda row: (row.primary.video is False, row.primary.bitrate or 0))
    if quality:
        eligible = [row for row in options if (row.primary.height or 0) <= quality]
        if not eligible:
            return min(options, key=lambda row: row.primary.height or 0)
        options = eligible
    return max(options, key=lambda row: (row.primary.height or 0, bool(row.sound or row.primary.audio),
                                         row.primary.bitrate or 0))


def resolve_job(static, analyzer, fetch, url, folder, quality, output_format, source_id=None, variant_id=None,
                show_options=False, selected=None):
    provider = provider_for(url)
    if provider.policy == "subscription" or blocked_page_path(url):
        raise resolver_error("ACCESS_RESTRICTED")
    if not provider.is_page(url) and not urlsplit(url).path.lower().endswith((".mp4", ".webm", ".m3u8", ".mpd")):
        raise MediaError(f"{provider.name} üzerinden tek bir video veya gönderi bağlantısı gir.", "FORMAT_UNSUPPORTED")
    if isinstance(selected, MediaSource):
        fetch.event(event="resolver", engine="static", provider=provider.key)
        fetch.event(event="source_selected", engine="static", protocol=selected.protocol)
        return static(fetch, selected.url, folder, quality, media_only=True,
                      variant_id=variant_id if selected.protocol in ("hls", "dash") else None)
    if isinstance(selected, Candidate) and analyzer:
        hosts = analyzer.allowed(fetch, url, provider)
        return fetch_variant(static, fetch, folder, quality, hosts, selected.engine,
                             chosen_variant(selected, variant_id, quality, output_format in AUDIO_FORMATS))
    last = None
    static_folder = folder / "static-input"
    static_folder.mkdir()
    try:
        fetch.event(event="resolver", engine="static", provider=provider.key)
        return static(fetch, url, static_folder, quality, source_id=source_id, variant_id=variant_id,
                      show_options=show_options)
    except SelectionRequired:
        raise
    except MediaError as error:
        if error.code not in SAFE_FALLBACK:
            raise
        last = error
        fetch.event(event="resolver_result", engine="static", code=error.code)
        shutil.rmtree(static_folder)
    if not analyzer:
        raise last
    hosts = analyzer.allowed(fetch, url, provider)
    engines = [engine for engine in ("yt-dlp", "playwright") if analyzer.available.get(engine)
               and (provider.extractors if engine == "yt-dlp" else provider.policy == "public")]
    for engine in engines:
        ensure_active(fetch.cancelled, fetch.deadline)
        fetch.update(state="resolving", stage=f"Sayfa {'yt-dlp' if engine == 'yt-dlp' else 'Chromium'} ile inceleniyor")
        fetch.event(event="resolver", engine=engine, provider=provider.key)
        try:
            report = analyzer.analyze(fetch, url, hosts, engine)
            candidates = advanced_candidates(fetch, url, engine, report, hosts, output_format)
            if source_id:
                candidate = next((row for row in candidates if row.source_id == source_id), None)
                if candidate is None:
                    continue
            elif len(candidates) > 1 or len(candidates[0].variants) > 1:
                raise SelectionRequired(candidates)
            else:
                candidate = candidates[0]
            variant = chosen_variant(candidate, variant_id, quality, output_format in AUDIO_FORMATS)
            return fetch_variant(static, fetch, folder, quality, hosts, engine, variant)
        except SelectionRequired:
            raise
        except MediaError as error:
            fetch.event(event="resolver_result", engine=engine, code=error.code)
            if error.code not in SAFE_FALLBACK:
                raise
            last = error
    raise last
