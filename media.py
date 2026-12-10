"""Bounded HTTPS discovery and offline media processing."""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit
from providers import blocked_page_path, provider_for

MANIFEST_LIMIT = 1024 * 1024
HTML_LIMIT = 2 * MANIFEST_LIMIT
SAMPLE_LIMIT = 8192
CHUNK_SIZE = 65536
DOMAIN = re.compile(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')
NUMERIC_LABEL = re.compile(r'(?:[0-9]+|0x[0-9a-f]+)\Z')
SOURCE_KEY = secrets.token_bytes(32)
FRAGMENT_SUFFIXES = ('.m4s', '.ts', '.cmfv', '.cmfa')


class MediaError(Exception):
    def __init__(self, message, code='MEDIA_INVALID', *, retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class SelectionRequired(MediaError):
    def __init__(self, candidates):
        super().__init__('Birden fazla medya bulundu. Hazırlamak istediğin kaynağı seç.', 'MULTIPLE_SOURCES')
        self.sources = tuple(candidates)
        self.candidates = [candidate.public(i) for i, candidate in enumerate(self.sources, 1)]


def ensure_active(cancelled, deadline=None):
    if cancelled():
        raise MediaError('İşlem iptal edildi.', 'CANCELLED')
    if deadline is not None and time.monotonic() >= deadline:
        raise MediaError('İşlem zaman aşımına uğradı.', 'TIMEOUT', retryable=True)


def public_address(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return False
        if ip.sixtofour or ip.teredo or ip.scope_id:
            return False
        if ip not in ipaddress.IPv6Network('2000::/3'):
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local)


class PinnedHTTPS(http.client.HTTPSConnection):
    transport = None

    def connect(self):
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not public_address(answer[4][0]) for answer in addresses):
            raise MediaError('Özel veya ayrılmış ağ adresi engellendi.', 'HOST_NOT_ALLOWED')
        # The kernel sees the validated socket address, never the original hostname.
        last_error = None
        deadline = time.monotonic() + self.timeout
        for af, typ, proto, _, addr in addresses:
            if time.monotonic() >= deadline:
                break
            sock = socket.socket(af, typ, proto)
            sock.settimeout(max(0.1, deadline - time.monotonic()))
            self.transport = sock
            try:
                sock.connect(addr)
                tls = self._context.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False)
                self.transport = tls
                tls.do_handshake()
                self.sock = tls
                return
            except ssl.SSLError:
                self.transport.close()
                raise
            except OSError as error:
                self.transport.close()
                last_error = error
        if last_error:
            raise last_error
        raise TimeoutError()

    def abort(self):
        transport = self.transport
        if transport is not None:
            try:
                transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def source_kind(sample, mime):
    cleaned = sample.removeprefix(b'\xef\xbb\xbf').lstrip()
    beginning = cleaned[:128].lower()
    if beginning.startswith(b'#extm3u'):
        return 'hls'
    if beginning.startswith((b'<!doctype html', b'<html', b'<head', b'<body', b'<script', b'<video', b'<audio', b'<iframe', b'<meta', b'<title', b'<base', b'<!--')):
        return 'html'
    if re.match(rb'(?:<\?xml[^>]*\?>\s*)?<(?:[\w.-]+:)?MPD(?:\s|>)', cleaned):
        return 'dash'
    signature = (
        sample[4:8] in (b'ftyp', b'moov', b'mdat', b'wide', b'free') or
        sample.startswith((b'\x1aE\xdf\xa3', b'OggS', b'ID3', b'fLaC', b'FLV', b'\x00\x00\x01\xba', b'0&\xb2u\x8ef\xcf\x11')) or
        (sample.startswith((b'RIFF', b'RF64')) and sample[8:12] in (b'AVI ', b'WAVE')) or
        (len(sample) >= 2 and sample[0] == 255 and sample[1] & 224 == 224)
    )
    if signature:
        return 'direct'
    if sample[4:8] in (b'moof', b'styp', b'sidx', b'emsg', b'prft') or (
        len(sample) > 376 and sample[0] == sample[188] == sample[376] == 71
    ):
        return 'segment'
    if mime in ('text/html', 'application/xhtml+xml'):
        return 'html'
    if 'mpegurl' in mime:
        return 'hls'
    if 'dash+xml' in mime:
        return 'dash'
    if beginning.startswith((b'{', b'[')) or 'json' in mime or mime.startswith('text/'):
        return 'unsupported'
    if mime.startswith(('video/', 'audio/')):
        return 'probe'
    return 'unsupported'


def reference_url(base, ref):
    try:
        return urljoin(base, ref)
    except ValueError:
        raise MediaError('Kaynakta geçersiz bir bağlantı bulundu.', 'INVALID_URL') from None


class Fetcher:
    def __init__(self, hosts, limit, update=lambda **kw: None, *, cancelled=lambda: False, timeout=180,
                 segment_limit=500):
        self.hosts = hosts
        self.limit = limit
        self.total = 0
        self.deadline = time.monotonic() + timeout
        self.update = update
        self.cancelled = cancelled
        self.diagnostics = []
        self._context = None
        self._last_report = 0.0
        self._transfer_start = None
        self.segment_limit = segment_limit
        self.uncertain_total = False
        self.last_size = None

    def event(self, **data):
        if len(self.diagnostics) < 128:
            self.diagnostics.append(data)

    @staticmethod
    def validate_url(url):
        try:
            if len(url) > 4096 or '\\' in url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
                raise ValueError()
            p = urlsplit(url)
            if p.scheme != 'https' or not p.hostname or p.username is not None or p.password is not None or p.port not in (None, 443):
                raise ValueError()
            if p.netloc.endswith(':') or '%' in p.netloc:
                raise ValueError()
            host = p.hostname.encode('idna').decode('ascii').lower()
            if not DOMAIN.fullmatch(host) or all(NUMERIC_LABEL.fullmatch(label) for label in host.split('.')):
                raise ValueError()
            path = quote(p.path or '/', safe="/%:@!$&'()*+,;=-._~")
            query = quote(p.query, safe="/?%:@!$&'()*+,;=-._~")
            return p._replace(netloc=host, path=path, query=query, fragment='')
        except (ValueError, UnicodeError):
            raise MediaError('Geçerli bir HTTPS medya bağlantısı gir.', 'INVALID_URL') from None

    def check(self, url):
        p = self.validate_url(url)
        if p.hostname not in self.hosts:
            raise MediaError('Bu alan adı izin listesinde değil. Sunucu yöneticisi yalnızca yetkili kaynakları ekleyebilir.', 'HOST_NOT_ALLOWED')
        return p

    def start_transfer(self, expected=None):
        if self._transfer_start is None:
            self._transfer_start = (time.monotonic(), self.total)
        self.update(state='fetching', stage='Medya alınıyor', bytes_total=expected, progress=None, speed=None, eta=None)

    def report(self, *, total=None, force=False):
        now = time.monotonic()
        if not force and now - self._last_report < 0.25:
            return
        self._last_report = now
        data = {'bytes': self.total}
        if self._transfer_start is not None:
            started, base = self._transfer_start
            elapsed = now - started
            speed = (self.total - base) / elapsed if elapsed >= 0.25 else None
            data.update(bytes_total=total, speed=round(speed) if speed else None, eta=None, progress=None)
            if total and self.total < total:
                data['progress'] = min(99.9, round(self.total / total * 100, 1))
                if speed:
                    data['eta'] = math.ceil((total - self.total) / speed)
        self.update(**data)

    def read(self, url, path=None, cap=None, *, purpose='analysis', prefix=False):
        self.last_size = None
        for attempt in range(2):
            try:
                return self._request(url, path, cap, purpose, prefix)
            except MediaError as error:
                if not error.retryable or attempt:
                    raise
                self.event(event='retry', code=error.code, purpose=purpose)
                retry_at = time.monotonic() + 0.25
                while time.monotonic() < retry_at:
                    ensure_active(self.cancelled, self.deadline)
                    time.sleep(0.05)

    def _request(self, url, path, cap, purpose, prefix):
        for _ in range(6):
            ensure_active(self.cancelled, self.deadline)
            if self.total >= self.limit:
                raise MediaError('Dosya veya işlem boyutu sınırı aşıldı.', 'SIZE_LIMIT')
            p = self.check(url)
            if self._context is None:
                self._context = ssl.create_default_context()
            conn = PinnedHTTPS(p.hostname, timeout=min(10, max(0.1, self.deadline - time.monotonic())), context=self._context)
            stop_watchdog = threading.Event()
            watchdog = None
            response = None
            if hasattr(conn, 'abort'):
                watchdog = threading.Thread(target=self._watch_request, args=(conn, stop_watchdog), daemon=True)
                watchdog.start()
            try:
                requested_sample = min(cap or SAMPLE_LIMIT, self.limit-self.total)
                headers = {
                    'Accept-Encoding': 'identity', 'User-Agent': 'TuttugunuIndir/1.3',
                }
                if prefix:
                    headers['Range'] = f'bytes=0-{requested_sample-1}'
                conn.request('GET', p.path + ('?' + p.query if p.query else ''), headers=headers)
                response = conn.getresponse()
                ensure_active(self.cancelled, self.deadline)
                self.event(event='http', status=response.status, purpose=purpose)
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader('Location')
                    if not location:
                        raise MediaError('Yönlendirme adresi eksik.', 'HTTP_ERROR')
                    url = reference_url(p.geturl(), location)
                    continue
                if response.status in (401, 402, 403, 451):
                    raise MediaError('Kaynak bu içeriğe doğrudan erişim izni vermedi. Sağlayıcının resmî sayfasını kullan.', 'ACCESS_RESTRICTED')
                if response.status == 404:
                    raise MediaError('Kaynak adresi bulunamadı veya artık kullanılmıyor.', 'SOURCE_NOT_FOUND')
                partial = None
                if response.status == 206 and prefix:
                    partial = re.fullmatch(r'bytes 0-(\d{1,17})/(\d{1,17}|\*)', response.getheader('Content-Range') or '')
                    if not partial or int(partial[1]) >= requested_sample or (partial[2] != '*' and int(partial[2]) <= int(partial[1])):
                        raise MediaError('Kaynak geçersiz bir örnek aralığı döndürdü.', 'HTTP_ERROR')
                elif response.status == 429:
                    raise MediaError('Kaynak geçici istek sınırı uyguladı. Daha sonra tekrar dene.', 'UPSTREAM_RATE_LIMIT')
                elif response.status != 200:
                    raise MediaError(f'Kaynak sunucusu HTTP {response.status} döndürdü.', 'HTTP_ERROR',
                                     retryable=response.status in (408, 425, 500, 502, 503, 504))
                if (response.getheader('Content-Encoding', 'identity') or 'identity').lower() != 'identity':
                    raise MediaError('Desteklenmeyen HTTP içerik kodlaması.', 'FORMAT_UNSUPPORTED')
                mime = str(response.getheader('Content-Type', '') or '').split(';')[0].strip().lower()
                length = response.getheader('Content-Length')
                encoding = response.getheader('Transfer-Encoding')
                if length is not None and (not length.isascii() or not length.isdigit() or len(length) > 18):
                    raise MediaError('Kaynak sunucusu geçersiz dosya uzunluğu bildirdi.', 'HTTP_ERROR')
                if encoding is not None and (encoding.lower() != 'chunked' or not getattr(response, 'chunked', False)):
                    raise MediaError('Kaynak sunucusu desteklenmeyen bir aktarım biçimi bildirdi.', 'HTTP_ERROR')
                if length is not None and encoding is not None:
                    raise MediaError('Kaynak sunucusu çelişkili aktarım başlıkları döndürdü.', 'HTTP_ERROR')
                expected = int(length) if length is not None else None
                if partial and expected is not None and expected != int(partial[1])+1:
                    raise MediaError('Kaynak örnek aralığının uzunluğunu doğrulamadı.', 'HTTP_ERROR')
                self.last_size = (int(partial[2]) if partial[2] != '*' else None) if partial else expected
                maximum = min(self.limit - self.total, cap if cap is not None else self.limit)
                return self._body(response, p.geturl(), mime, path, expected, maximum, purpose, prefix)
            except ssl.SSLError:
                ensure_active(self.cancelled, self.deadline)
                raise MediaError('Kaynak sunucusunun güvenli bağlantısı doğrulanamadı.', 'TLS_ERROR') from None
            except socket.gaierror:
                ensure_active(self.cancelled, self.deadline)
                raise MediaError('Kaynak alan adı çözümlenemedi.', 'DNS_ERROR', retryable=True) from None
            except TimeoutError:
                ensure_active(self.cancelled, self.deadline)
                raise MediaError('Kaynak sunucusu zamanında yanıt vermedi.', 'TIMEOUT', retryable=True) from None
            except (OSError, http.client.HTTPException):
                ensure_active(self.cancelled, self.deadline)
                raise MediaError('Kaynak sunucusuyla güvenli bağlantı kurulamadı.', 'NETWORK_ERROR', retryable=True) from None
            finally:
                if isinstance(response, http.client.HTTPResponse):
                    response.close()
                conn.close()
                stop_watchdog.set()
                if watchdog is not None:
                    watchdog.join()
        raise MediaError('Kaynak çok fazla yönlendirme döndürdü.', 'HTTP_ERROR')

    def _watch_request(self, conn, stop):
        while not stop.wait(0.25):
            if self.cancelled() or time.monotonic() >= self.deadline:
                conn.abort()

    def _body(self, response, url, mime, path, expected, maximum, purpose, prefix):
        if maximum <= 0 or (not prefix and expected is not None and expected > maximum):
            raise MediaError('Dosya veya işlem boyutu sınırı aşıldı.', 'SIZE_LIMIT')
        count = 0
        buf = bytearray()
        try:
            output = Path(path).open('wb') if path else None
        except OSError:
            raise MediaError('Geçici medya dosyası oluşturulamadı.', 'INSUFFICIENT_STORAGE') from None
        try:
            first = True
            aggregate_total = None
            while not prefix or count < maximum:
                ensure_active(self.cancelled, self.deadline)
                length = min(SAMPLE_LIMIT if first else CHUNK_SIZE, maximum - count + (0 if prefix else 1))
                chunk = response.read1(length)
                if first and purpose in ('source', 'document') and not prefix:
                    head = bytearray(chunk)
                    while head and len(head) < length:
                        ensure_active(self.cancelled, self.deadline)
                        more = response.read1(length - len(head))
                        if not more:
                            break
                        head.extend(more)
                    chunk = bytes(head)
                if not chunk:
                    break
                if first and purpose in ('source', 'document') and not prefix:
                    kind = source_kind(chunk, mime)
                    # Header sniffing sets a smaller cap for documents and rejects obvious non-media.
                    if kind in ('html', 'hls', 'dash'):
                        maximum = min(maximum, HTML_LIMIT if kind == 'html' else MANIFEST_LIMIT)
                    if purpose == 'source':
                        if kind == 'unsupported':
                            raise MediaError('Kaynakta desteklenen bir medya veya sayfa bulunamadı.', 'FORMAT_UNSUPPORTED')
                        if kind == 'segment' or urlsplit(url).path.lower().endswith(FRAGMENT_SUFFIXES):
                            raise MediaError('Tek yayın parçası tam video değildir.', 'FORMAT_UNSUPPORTED')
                        if kind in ('direct', 'probe'):
                            aggregate_total = self.total + expected if expected is not None and not self.uncertain_total else None
                            self.start_transfer(aggregate_total)
                    if expected is not None and expected > maximum:
                        raise MediaError('Dosya veya işlem boyutu sınırı aşıldı.', 'SIZE_LIMIT')
                first = False
                count += len(chunk)
                self.total += len(chunk)
                if count > maximum:
                    raise MediaError('Dosya veya işlem boyutu sınırı aşıldı.', 'SIZE_LIMIT')
                if output:
                    try:
                        output.write(chunk)
                    except OSError:
                        raise MediaError('Medya geçici diske yazılamadı.', 'INSUFFICIENT_STORAGE') from None
                else:
                    buf.extend(chunk)
                self.report(total=aggregate_total)
            ensure_active(self.cancelled, self.deadline)
            if not prefix and expected is not None and count != expected:
                raise MediaError('Kaynak aktarımı kesildi. Dosya eksik alındı.', 'NETWORK_ERROR', retryable=True)
            self.report(total=aggregate_total, force=True)
            return url, mime, bytes(buf)
        finally:
            if output:
                output.close()

def display_text(value, limit=140):
    if not isinstance(value, str):
        return ''
    value = ''.join(c for c in value if c.isprintable() and c not in '\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069')
    # A title sometimes contains a signed URL rather than a name.
    if len(value) > 2048 or re.search(r'(?i)(?:https?://|www\.|token=|signature=|password=)', value):
        return ''
    return ' '.join(value.split())[:limit]


@dataclass(frozen=True)
class Reference:
    url: str
    method: str
    title: str = ''
    height: int | None = None
    width: int | None = None


@dataclass(frozen=True)
class MediaSource:
    url: str
    title: str
    discovery_method: str
    protocol: str
    variants: tuple = ()
    validation: str = 'sample_checked'

    @property
    def source_id(self):
        return hashlib.blake2b(self.url.encode(), key=SOURCE_KEY, digest_size=16).hexdigest()

    def public(self, index):
        return {
            'source_id': self.source_id, 'title': self.title or f'Medya {index}',
            'protocol': self.protocol, 'discovery_method': self.discovery_method,
            'access_status': 'available' if self.validation == 'sample_checked' else 'listed',
            'protection_status': 'unknown', 'validation_status': self.validation,
            'variants': self.variants,
        }


class Links(HTMLParser):
    def __init__(self, page_url=''):
        super().__init__()
        self.refs = []
        self.base = None
        self.ld = None
        self.page_url = page_url
        self.provider = provider_for(page_url)

    def add(self, url, method, title='', height=None, width=None):
        if isinstance(url, str) and len(self.refs) < 32 and len(url) <= 4096:
            self.refs.append(Reference(url.strip(), method, display_text(title), numeric(height, 8192),
                                       numeric(width, 8192)))

    def handle_starttag(self, tag, attrs):
        a = {key: value or '' for key, value in attrs}
        title = a.get('title') or a.get('aria-label', '')
        if tag == 'base' and self.base is None and a.get('href'):
            self.base = a['href']
        if tag == 'script' and a.get('type', '').lower() in ('application/ld+json', 'application/json'):
            self.ld = []
        if tag in ('video', 'audio', 'source'):
            for key in ('src', 'data-src', 'data-video-src', 'data-hls', 'data-dash'):
                self.add(a.get(key), 'html_media', title, a.get('data-height') or a.get('height'),
                         a.get('data-width') or a.get('width'))
        if tag == 'a' and a.get('href'):
            try:
                target = urlsplit(reference_url(self.page_url, a['href']))
            except (MediaError, ValueError):
                target = None
            if target and re.search(r'\.(?:mp4|m4a|mp3|webm|mov|og[agv]|flac|mkv|wav)$', target.path, re.I):
                if 'download' in a:
                    self.add(a['href'], 'download_link', title)
                elif self.provider.key == 'wikimedia' and 'internal' in a.get('class', '').split():
                    self.add(a['href'], 'download_link', title)
                elif self.provider.key == 'archive' and target.path.startswith(
                    urlsplit(self.page_url).path.replace('/details/', '/download/', 1).rstrip('/') + '/'
                ):
                    self.add(a['href'], 'download_link', title)
        if tag == 'iframe' and a.get('src'):
            self.add(a['src'], 'embed', title)
        if tag == 'meta' and a.get('property', '').lower() in (
            'og:video', 'og:video:url', 'og:video:secure_url', 'og:audio', 'og:audio:secure_url',
        ):
            self.add(a.get('content'), 'open_graph')

    def handle_endtag(self, tag):
        if tag != 'script' or self.ld is None:
            return
        try:
            stack = [json.loads(''.join(self.ld))]
            count = 0
            while stack and count < 1000:
                value = stack.pop()
                count += 1
                if isinstance(value, dict):
                    kinds = value.get('@type', [])
                    if isinstance(kinds, str):
                        kinds = [kinds]
                    if isinstance(kinds, list) and any(isinstance(kind, str) and kind.removeprefix('https://schema.org/').removeprefix('http://schema.org/') in ('VideoObject', 'AudioObject') for kind in kinds):
                        self.add(value.get('contentUrl'), 'json_ld', value.get('name'))
                        self.add(value.get('embedUrl'), 'embed', value.get('name'))
                    for key in ('hlsUrl', 'dashUrl', 'playbackUrl', 'videoUrl'):
                        self.add(value.get(key), 'page_json', value.get('name'))
                    stack.extend(value.values())
                elif isinstance(value, list):
                    stack.extend(value)
        except (ValueError, RecursionError):
            pass
        finally:
            self.ld = None

    def handle_data(self, data):
        if self.ld is not None:
            self.ld.append(data)


class HtmlResolver:
    def __init__(self, fetch):
        self.fetch = fetch
        self.visited = set()
        self.candidates = {}
        self.failures = []
        self.count = 0

    def discover(self, url, html, depth=0):
        if depth >= 3:
            self.failures.append(MediaError('Çok fazla iç içe kaynak.', 'FORMAT_UNSUPPORTED'))
            return
        self.visited.add(url)
        provider = provider_for(url)
        if provider.policy == 'subscription' or blocked_page_path(url):
            raise MediaError('Sağlayıcı bu sayfada giriş veya abonelik istiyor.', 'ACCESS_RESTRICTED')
        links = Links(url)
        links.feed(html.decode('utf-8-sig', errors='replace'))
        links.close()
        try:
            base = reference_url(url, links.base) if links.base else url
        except MediaError:
            base = url
        # Resolve real media elements before generic embed frames, within one shared budget.
        priorities = {'download_link': 0, 'embed': 2}
        ordered = sorted(links.refs, key=lambda ref: priorities.get(ref.method, 1))
        if provider.key == 'archive' and any(ref.method == 'download_link' for ref in ordered):
            ordered = [ref for ref in ordered if ref.method == 'download_link']
        for ref in ordered:
            if provider.policy == 'explicit_download' and ref.method != 'download_link':
                continue
            if self.count >= 16:
                break
            try:
                target = self.fetch.check(reference_url(base, ref.url)).geturl()
                parsed_target = urlsplit(target)
                if provider.key == 'wikimedia' and (
                    parsed_target.hostname != 'upload.wikimedia.org' or
                    not parsed_target.path.startswith('/wikipedia/commons/') or
                    unquote(re.split(r'(?i)file(?::|%3a)', urlsplit(url).path, maxsplit=1)[-1])
                    not in unquote(parsed_target.path).split('/')
                ):
                    continue
                if blocked_page_path(target) or provider_for(target).policy == 'subscription':
                    continue
                if target in self.visited:
                    continue
                self.visited.add(target)
                self.count += 1
                container = parsed_target.path.rsplit('.', 1)[-1].lower()
                official_listing = ((provider.key == 'wikimedia' and ref.method in ('html_media', 'download_link')) or
                                    (provider.key == 'archive' and ref.method == 'download_link' and
                                     parsed_target.hostname in provider.hosts))
                if official_listing and container in (
                    'ogv', 'ogg', 'oga', 'webm', 'mov', 'mp4', 'flac', 'wav', 'opus', 'mp3'
                ):
                    variants = ({'variant_id': 'direct', 'format_id': 'orijinal' if ref.method == 'download_link' else 'video',
                                 'height': ref.height or None, 'width': ref.width or None,
                                 'protocol': 'direct', 'container': container},)
                    self.candidates.setdefault(target, MediaSource(target, ref.title, ref.method, 'direct',
                                                                   variants, 'provider_listed'))
                    self.fetch.event(event='candidate', method=ref.method, protocol='direct', validation='provider_listed')
                    continue
                final, mime, sample = self.fetch.read(target, cap=SAMPLE_LIMIT, purpose='sample', prefix=True)
                kind = source_kind(sample, mime)
                if kind == 'html':
                    if final != target and final in self.visited:
                        continue
                    if depth >= 2:
                        raise MediaError('Çok fazla iç içe kaynak.', 'FORMAT_UNSUPPORTED')
                    final, _, html = self.fetch.read(final, cap=HTML_LIMIT, purpose='document')
                    self.discover(final, html, depth+1)
                elif kind in ('hls', 'dash', 'direct') and not urlsplit(final).path.lower().endswith(FRAGMENT_SUFFIXES):
                    # Document references are never taken at face value.
                    variants = sampled_variants(kind, sample)
                    if not variants and kind == 'direct':
                        variants = ({'variant_id': 'direct', 'format_id': 'orijinal' if ref.method == 'download_link' else 'video',
                                     'height': ref.height or None, 'width': ref.width or None, 'protocol': 'direct',
                                     'container': container if len(container) < 8 else None,
                                     'estimated_size': self.fetch.last_size, 'size_is_estimate': False},)
                    self.candidates.setdefault(final, MediaSource(target, ref.title, ref.method, kind, variants))
                    self.fetch.event(event='candidate', method=ref.method, protocol=kind, validation='sample_checked')
                else:
                    self.failures.append(MediaError('Sayfadaki başvuru desteklenen bir medya dosyası değil.', 'FORMAT_UNSUPPORTED'))
            except MediaError as error:
                if error.code in ('CANCELLED', 'SIZE_LIMIT', 'UPSTREAM_RATE_LIMIT'):
                    raise
                ensure_active(self.fetch.cancelled, self.fetch.deadline)
                self.failures.append(error)
                self.fetch.event(event='rejected_candidate', code=error.code, method=ref.method)
        if provider.policy == 'explicit_download' and not self.candidates:
            raise MediaError('Bu Vimeo sayfasında açık bir indirme bağlantısı bulunamadı.', 'SOURCE_NOT_FOUND')

    def choose(self, source_id):
        candidates = list(self.candidates.values())
        if source_id:
            for candidate in candidates:
                if candidate.source_id == source_id:
                    return candidate
            raise MediaError('Seçilen kaynak güncellendi veya artık erişilemiyor. Bağlantıyı yeniden hazırla.', 'SOURCE_NOT_FOUND')
        if len(candidates) > 1:
            raise SelectionRequired(candidates)
        if candidates:
            return candidates[0]
        if self.failures and all(error.code == self.failures[0].code for error in self.failures):
            raise self.failures[0]
        raise MediaError('Sayfada erişimi doğrulanan medya bulunamadı. Sağlayıcı izin veriyorsa doğrudan medya bağlantısını kullan.', 'SOURCE_NOT_FOUND')


DEMUX = 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mpegts,mpeg,mpegvideo,avi,ogg,flv,asf,aac,mp3,wav,flac'
INPUT_FLAGS = ('-protocol_whitelist', 'file', '-format_whitelist', DEMUX, '-max_streams', '32', '-probesize', '5000000')
MOV_NO_REFERENCES = ('-enable_drefs', '0', '-use_absolute_path', '0')
ENV_KEYS = {'PATH', 'LANG', 'LC_ALL', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP'}
STDOUT_LIMIT = 1024 * 1024


def run(args, timeout=180, *, cancelled=lambda: False, on_progress=None):
    ensure_active(cancelled)
    executable = shutil.which(args[0])
    if not executable:
        raise MediaError('FFmpeg veya FFprobe bulunamadı. Kurulum tanılamasını çalıştır.', 'CONFIG_ERROR')
    env = {key: value for key, value in os.environ.items() if key.upper() in ENV_KEYS}
    env['AV_LOG_FORCE_NOCOLOR'] = '1'
    result = bytearray()
    overflowing = threading.Event()
    latest = []

    def read_stdout(pipe):
        if on_progress is not None:
            for line in iter(pipe.readline, b''):
                key, _, value = line.strip().partition(b'=')
                if key == b'out_time_us' and value.isdigit():
                    latest[:] = [int(value) / 1_000_000]
            return
        for chunk in iter(lambda: pipe.read1(CHUNK_SIZE), b''):
            if len(result) + len(chunk) > STDOUT_LIMIT:
                overflowing.set()
                return
            result.extend(chunk)

    try:
        process = subprocess.Popen([executable, *args[1:]], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   stdin=subprocess.DEVNULL, env=env, shell=False)
    except OSError:
        raise MediaError('Medya motoru başlatılamadı.', 'CONFIG_ERROR') from None

    reader = threading.Thread(target=read_stdout, args=(process.stdout,), daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    last_report = None
    try:
        while process.poll() is None:
            ensure_active(cancelled, deadline)
            if overflowing.is_set():
                raise MediaError('Medya doğrulama çıktısı sınırı aşıldı.', 'MEDIA_INVALID')
            if latest:
                stamp = latest[0]
                if last_report != stamp:
                    last_report = stamp
                    on_progress(stamp)
            try:
                process.wait(timeout=0.15)
            except subprocess.TimeoutExpired:
                continue
        reader.join()
        ensure_active(cancelled)
        if latest and latest[0] != last_report:
            on_progress(latest[0])
        if process.returncode or overflowing.is_set():
            raise MediaError('Medya motoru dosyayı işleyemedi.', 'FFMPEG_ERROR')
        return bytes(result)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        reader.join()
        process.stdout.close()


def valid_duration(value):
    try:
        number = float(value)
    except (ValueError, TypeError):
        return 0
    return number if 0 < number < 864000 else 0


def numeric(value, limit=2**53 - 1):
    text = str(value)
    if not text.isascii() or not text.isdigit() or len(text) > 16:
        return 0
    return min(int(text), limit)


def frame_rate(value):
    parts = str(value).split('/')
    if len(parts) == 2 and numeric(parts[1]):
        return round(numeric(parts[0]) / numeric(parts[1]), 3)
    return None


BMFF_CONTAINERS = {b'moov', b'trak', b'mdia', b'minf', b'stbl', b'moof', b'traf', b'mvex', b'sinf', b'schi'}
BMFF_PROTECTION = {b'pssh', b'tenc', b'senc', b'encv', b'enca', b'drms', b'drmi'}


def guard_iso_bmff(path, cancelled):
    with path.open('rb') as file:
        first = file.read(8)
        if first[4:8] not in (b'ftyp', b'moov', b'wide', b'free', b'mdat', b'styp'):
            return False
        scopes = [(0, path.stat().st_size, 0)]
        count = 0
        while scopes:
            at, end, depth = scopes.pop()
            while end - at >= 8:
                count += 1
                if count > 16000 or depth > 12:
                    raise MediaError('MP4 kapsayıcı yapısı doğrulama sınırını aşıyor.', 'MEDIA_INVALID')
                if count % 128 == 0:
                    ensure_active(cancelled)
                file.seek(at)
                header = file.read(8)
                size, kind = int.from_bytes(header[:4]), header[4:]
                header_size = 8
                if size == 1:
                    size, header_size = int.from_bytes(file.read(8)), 16
                elif size == 0:
                    size = end - at
                if size < header_size or at + size > end:
                    raise MediaError('MP4 kapsayıcı yapısı eksik veya bozuk.', 'MEDIA_INVALID')
                if kind in BMFF_PROTECTION:
                    raise MediaError('MP4 dosyasında şifreleme veya DRM işareti bulundu.', 'DRM_DETECTED')
                if kind in BMFF_CONTAINERS:
                    scopes.append((at + header_size, at + size, depth + 1))
                elif kind == b'stsd':
                    # FullBox flags and entry count precede each sample-entry box.
                    scopes.append((at + header_size + 8, at + size, depth + 1))
                at += size
    return True


def probe(path, *, cancelled=lambda: False):
    path = Path(path).resolve(strict=True)
    input_options = MOV_NO_REFERENCES if guard_iso_bmff(path, cancelled) else ()
    try:
        info = json.loads(run([
            'ffprobe', '-v', 'error', '-max_alloc', '67108864', *INPUT_FLAGS, *input_options,
            '-show_streams', '-show_format', '-of', 'json', str(path),
        ], 20, cancelled=cancelled))
    except MediaError as error:
        if error.code != 'FFMPEG_ERROR':
            raise
        raise MediaError('Dosyanın medya biçimi veya akışları doğrulanamadı.', 'MEDIA_INVALID') from None
    streams = info.get('streams', [])
    protected = any(
        s.get('codec_tag_string') in ('encv', 'enca', 'drms', 'drmi') or
        any('encryption' in str(x.get('side_data_type', '')).lower() for x in s.get('side_data_list', []))
        for s in streams
    )
    if protected:
        raise MediaError('Şifreli medya desteklenmiyor.', 'DRM_DETECTED')
    video = next((s for s in streams if s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic')), {})
    audio = next((s for s in streams if s.get('codec_type') == 'audio'), {})
    if not video and not audio:
        raise MediaError('Dosyada video veya ses akışı bulunamadı.', 'MEDIA_INVALID')
    fmt = info.get('format', {})
    width, height = numeric(video.get('width')), numeric(video.get('height'))
    if width > 8192 or height > 8192 or width * height > 16_777_216:
        raise MediaError('Video boyutları işlem kapasitesini aşıyor.', 'SIZE_LIMIT')
    return {
        'width': width, 'height': height,
        'video': video.get('codec_name'), 'audio': audio.get('codec_name'),
        'duration': valid_duration(fmt.get('duration')), 'size': path.stat().st_size,
        'video_duration': valid_duration(video.get('duration')), 'audio_duration': valid_duration(audio.get('duration')),
        'fps': frame_rate(video.get('avg_frame_rate')), 'bitrate': numeric(fmt.get('bit_rate')) or None,
        'container': fmt.get('format_name'), 'pixel_format': video.get('pix_fmt'),
    }
ATTRIBUTE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]+)')


def hls_attributes(line):
    payload = line.split(':', 1)[1]
    fields = ATTRIBUTE.findall(payload)
    if ','.join(f'{key}={value}' for key, value in fields) != payload:
        raise MediaError('HLS liste öznitelikleri geçersiz.', 'MEDIA_INVALID')
    attrs = {key: value.strip('"') for key, value in fields}
    if len(attrs) != len(fields):
        raise MediaError('HLS listesinde yinelenen öznitelik var.', 'MEDIA_INVALID')
    return attrs


def hls_master(lines):
    variants, audios = [], []
    for i, line in enumerate(lines[:-1]):
        if line.startswith('#EXT-X-MEDIA:'):
            attrs = hls_attributes(line)
            if attrs.get('TYPE') == 'AUDIO':
                audios.append(attrs)
        if line.startswith('#EXT-X-STREAM-INF:') and not lines[i+1].startswith('#'):
            attrs = hls_attributes(line)
            size = re.fullmatch(r'(\d+)[xX](\d+)', attrs.get('RESOLUTION', ''))
            width, height = (numeric(n) for n in size.groups()) if size else (0, 0)
            variants.append((height, numeric(attrs.get('BANDWIDTH')), lines[i+1], attrs.get('AUDIO'), width))
    return variants, audios


def preferred_quality(choices, quality):
    in_limit = [choice for choice in choices if not quality or 0 < choice[0] <= quality]
    return max(in_limit, key=lambda item: item[:2]) if in_limit else min(choices, key=lambda item: item[:2])


def get_hls(fetch, url, text, dest, quality, depth=0, visited=frozenset(), *, selection=None):
    lines = [line.strip() for line in text.lstrip('\ufeff').splitlines() if line.strip()]
    if depth > 3 or url in visited:
        raise MediaError('HLS alt liste sınırı aşıldı.', 'FORMAT_UNSUPPORTED')
    if not lines or lines[0] != '#EXTM3U':
        raise MediaError('HLS listesi geçersiz.', 'MEDIA_INVALID')
    visited = visited | {url}
    for line in lines:
        if line.startswith('#EXT-X-SESSION-KEY') or (
            line.startswith('#EXT-X-KEY') and line != '#EXT-X-KEY:METHOD=NONE'
        ):
            raise MediaError('Şifreli HLS yayınları desteklenmiyor.', 'DRM_DETECTED')
        if line.startswith(('#EXT-X-BYTERANGE', '#EXT-X-DISCONTINUITY', '#EXT-X-I-FRAME-STREAM-INF',
                            '#EXT-X-PART', '#EXT-X-PRELOAD-HINT', '#EXT-X-SKIP', '#EXT-X-DEFINE',
                            '#EXT-X-CONTENT-STEERING')):
            raise MediaError('Bu HLS yayın yapısı henüz desteklenmiyor.', 'FORMAT_UNSUPPORTED')

    variants, audios = hls_master(lines)
    if variants:
        selected = re.fullmatch(r'hls-(\d{1,3})(?:-(\d{1,3}))?', selection or '')
        chosen = variants[int(selected[1])] if selected and int(selected[1]) < len(variants) else preferred_quality(variants, quality)
        _, _, variant_ref, group, _ = chosen
        final, _, data = fetch.read(urljoin(url, variant_ref), cap=MANIFEST_LIMIT, purpose='manifest')
        files = get_hls(fetch, final, data.decode('utf-8-sig'), dest, quality, depth+1, visited)
        if group:
            tracks = [audio for audio in audios if audio.get('GROUP-ID') == group]
            if not tracks:
                raise MediaError('HLS ses grubu bulunamadı.', 'METADATA_INCOMPLETE')
            audio = next((track for track in tracks if track.get('DEFAULT') == 'YES'), tracks[0])
            if selected and selected[2] and int(selected[2]) < len(tracks):
                audio = tracks[int(selected[2])]
            if audio.get('URI'):
                final, _, data = fetch.read(urljoin(url, audio['URI']), cap=MANIFEST_LIMIT, purpose='manifest')
                audio_dest = dest.with_name(dest.stem + '-audio' + dest.suffix)
                files.extend(get_hls(fetch, final, data.decode('utf-8-sig'), audio_dest, 0, depth+1, visited))
        if len(files) > 2:
            raise MediaError('HLS listesinde ikiden fazla ayrı medya akışı var.', 'FORMAT_UNSUPPORTED')
        return files

    if '#EXT-X-ENDLIST' not in lines or any(line.startswith('#EXT-X-PLAYLIST-TYPE:EVENT') for line in lines):
        raise MediaError('Yalnızca tamamlanmış HLS VOD listeleri destekleniyor.', 'FORMAT_UNSUPPORTED')
    segments = []
    init = None
    new_segment = False
    for line in lines:
        if line.startswith('#EXT-X-MAP:'):
            attrs = hls_attributes(line)
            if not attrs.get('URI') or 'BYTERANGE' in attrs or init is not None or segments:
                raise MediaError('HLS başlangıç parçası desteklenmiyor.', 'FORMAT_UNSUPPORTED')
            init = attrs['URI']
        elif line.startswith('#EXTINF:'):
            length = line.partition(':')[2].split(',', 1)[0]
            if not valid_duration(length):
                raise MediaError('HLS parçasının süresi geçersiz.', 'MEDIA_INVALID')
            new_segment = True
        elif not line.startswith('#'):
            if not new_segment:
                raise MediaError('HLS parçasının süre bilgisi eksik.', 'METADATA_INCOMPLETE')
            segments.append(line)
            new_segment = False
    if new_segment or not segments or len(segments) + bool(init) > fetch.segment_limit:
        raise MediaError('HLS parça sayısı desteklenen sınırların dışında.', 'FORMAT_UNSUPPORTED')
    join_parts(fetch, url, ([init] if init else []) + segments, dest)
    return [dest]


def join_parts(fetch, url, parts, dest):
    tmp = dest.with_suffix('.piece')
    with dest.open('wb') as output:
        for i, ref in enumerate(parts, 1):
            ensure_active(fetch.cancelled, fetch.deadline)
            fetch.update(stage=f'Yayın parçası {i}/{len(parts)}')
            _, mime, _ = fetch.read(reference_url(url, ref), tmp, purpose='segment')
            with tmp.open('rb') as piece:
                kind = source_kind(piece.read(SAMPLE_LIMIT), mime)
                if kind not in ('direct', 'segment'):
                    raise MediaError('Yayın parçası geçerli bir medya dosyası değil.', 'MEDIA_INVALID')
                piece.seek(0)
                shutil.copyfileobj(piece, output, CHUNK_SIZE)
            tmp.unlink(missing_ok=True)
            fetch.event(event='segment', part=i, count=len(parts))


def dash_root(text):
    if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
        raise MediaError('Güvensiz DASH XML engellendi.', 'MEDIA_INVALID')
    root = ET.fromstring(text)
    for index, element in enumerate(root.iter(), 1):
        element.tag = element.tag.split('}')[-1]
        if index > 8192:
            raise MediaError('DASH XML eleman sınırı aşıldı.', 'SIZE_LIMIT')
        if element.tag.lower() in ('contentprotection', 'pssh', 'pro', 'license', 'laurl'):
            raise MediaError('DRM korumalı DASH desteklenmiyor.', 'DRM_DETECTED')
        if any(key.split('}')[-1].lower() in ('default_kid', 'encryption') for key in element.attrib):
            raise MediaError('DRM korumalı DASH desteklenmiyor.', 'DRM_DETECTED')
    if root.tag != 'MPD':
        raise MediaError('DASH kök elemanı geçersiz.', 'MEDIA_INVALID')
    if root.get('type', 'static') != 'static':
        raise MediaError('Canlı DASH desteklenmiyor.', 'FORMAT_UNSUPPORTED')
    periods = root.findall('Period')
    if len(periods) != 1:
        raise MediaError('Yalnızca tek dönemli DASH destekleniyor.', 'FORMAT_UNSUPPORTED')
    return root, periods[0]


def dash_choices(period, kind):
    result = []
    for adaptation in period.findall('AdaptationSet'):
        for representation in adaptation.findall('Representation'):
            mime = representation.get('mimeType', adaptation.get('mimeType', adaptation.get('contentType', '')))
            if mime.split('/')[0] == kind:
                height = numeric(representation.get('height', adaptation.get('height')))
                result.append((height, numeric(representation.get('bandwidth')), adaptation, representation))
    return result


def dash_base(parent, url):
    base = parent.find('BaseURL')
    return urljoin(url, base.text.strip()) if base is not None and base.text else url


def dash_seconds(iso):
    match = re.fullmatch(r'PT(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?', iso)
    if not match:
        return 0
    return valid_duration(sum(float(value or 0) * multiplier for value, multiplier in zip(match.groups(), (3600, 60, 1))))


def dash_expand(pattern, representation, number, stamp):
    pattern = pattern.replace('$$', '\x00')
    values = {'RepresentationID': representation.get('id', ''), 'Bandwidth': representation.get('bandwidth', ''),
              'Number': number, 'Time': stamp}

    def substitute(match):
        value = values[match[1]]
        return f'{int(value):0{int(match[2])}d}' if match[2] else str(value)

    result = re.sub(r'\$(RepresentationID|Bandwidth|Number|Time)(?:%0([1-9][0-9]?)d)?\$', substitute, pattern)
    if '$' in result or len(result) > 4096:
        raise MediaError('DASH şablonu desteklenmiyor.', 'FORMAT_UNSUPPORTED')
    return result.replace('\x00', '$')


def dash_stamps(template, timeline, seconds, scale, *, limit=499):
    if timeline is None:
        duration = numeric(template.get('duration'))
        if not seconds or not duration:
            raise MediaError('DASH yayın süresi belirlenemedi.', 'METADATA_INCOMPLETE')
        count = math.ceil(seconds * scale / duration)
        if not 1 <= count <= limit:
            raise MediaError('DASH parça sınırı aşıldı.', 'FORMAT_UNSUPPORTED')
        return [index * duration for index in range(count)]

    stamps, stamp = [], 0
    segments = timeline.findall('S')
    for index, segment in enumerate(segments):
        stamp = int(segment.get('t', stamp))
        duration = int(segment.get('d', '0'))
        repeat = int(segment.get('r', '0'))
        if stamp < 0 or duration <= 0 or repeat < -1:
            raise MediaError('DASH zaman çizelgesi geçersiz.', 'MEDIA_INVALID')
        if repeat == -1:
            if index + 1 < len(segments):
                end = int(segments[index+1].get('t', '-1'))
            elif seconds:
                end = math.ceil(seconds * scale) + numeric(template.get('presentationTimeOffset'))
            else:
                end = -1
            if end <= stamp:
                raise MediaError('DASH zaman çizelgesinin sonu belirlenemedi.', 'METADATA_INCOMPLETE')
            repeat = (end - stamp + duration - 1) // duration - 1
        if len(stamps) + repeat + 1 > limit:
            raise MediaError('DASH sonlu zaman çizelgesi sınırı aşıldı.', 'FORMAT_UNSUPPORTED')
        stamps.extend(stamp + index * duration for index in range(repeat + 1))
        stamp += (repeat + 1) * duration
    return stamps


def dash_refs(doc, period, adaptation, representation, base, *, limit=500):
    parents = (period, adaptation, representation)
    segment_list, timeline = None, None
    template = {}
    for parent in parents:
        element = parent.find('SegmentList')
        if element is not None:
            segment_list = element
        element = parent.find('SegmentTemplate')
        if element is not None:
            template.update(element.attrib)
            if element.find('SegmentTimeline') is not None:
                timeline = element.find('SegmentTimeline')
    if segment_list is not None:
        refs = []
        init = segment_list.find('Initialization')
        if init is not None:
            if init.get('range') or not init.get('sourceURL'):
                raise MediaError('DASH byte-range desteklenmiyor.', 'FORMAT_UNSUPPORTED')
            refs.append(init.get('sourceURL'))
        segments = segment_list.findall('SegmentURL')
        if not segments:
            raise MediaError('DASH parça listesi boş.', 'MEDIA_INVALID')
        for segment in segments:
            if segment.get('mediaRange') or not segment.get('media'):
                raise MediaError('DASH parça adresi desteklenmiyor.', 'FORMAT_UNSUPPORTED')
            refs.append(segment.get('media'))
        return refs
    if not template:
        if representation.find('BaseURL') is not None and urlsplit(base).path.lower().endswith(('.mp4', '.m4a', '.webm')):
            return [base]
        raise MediaError('DASH segment bilgisi eksik veya desteklenmiyor.', 'FORMAT_UNSUPPORTED')
    if not template.get('media') or not template.get('initialization'):
        raise MediaError('DASH segment şablonu eksik.', 'METADATA_INCOMPLETE')
    scale = numeric(template.get('timescale', '1'))
    number = int(template.get('startNumber', '1'))
    if not scale or number < 0:
        raise MediaError('DASH zaman ölçeği geçersiz.', 'MEDIA_INVALID')
    seconds = dash_seconds(period.get('duration', doc.get('mediaPresentationDuration', '')))
    stamps = dash_stamps(template, timeline, seconds, scale, limit=limit-1)
    if not stamps:
        raise MediaError('DASH zaman çizelgesinde parça yok.', 'MEDIA_INVALID')
    refs = [dash_expand(template['initialization'], representation, number, stamps[0])]
    refs.extend(dash_expand(template['media'], representation, number+i, stamp) for i, stamp in enumerate(stamps))
    return refs


def get_dash(fetch, url, text, folder, quality, *, selection=None):
    root, period = dash_root(text)
    files = []
    selected = re.fullmatch(r'dash-(video|audio)-(\d{1,3})', selection or '')
    for kind in ('video', 'audio'):
        choices = dash_choices(period, kind)
        if not choices:
            continue
        choice = choices[int(selected[2])] if selected and selected[1] == kind and int(selected[2]) < len(choices) \
            else preferred_quality(choices, quality if kind == 'video' else 0)
        _, _, adaptation, representation = choice
        base = url
        for parent in (root, period, adaptation, representation):
            base = dash_base(parent, base)
        refs = dash_refs(root, period, adaptation, representation, base, limit=fetch.segment_limit)
        if not 1 <= len(refs) <= fetch.segment_limit:
            raise MediaError('DASH parça sınırı aşıldı.', 'FORMAT_UNSUPPORTED')
        dest = folder / (kind + '.input')
        join_parts(fetch, base, refs, dest)
        files.append(dest)
    if not files:
        raise MediaError('DASH listesinde ses veya video akışı bulunamadı.', 'SOURCE_NOT_FOUND')
    return files


def sampled_variants(protocol, sample):
    if protocol not in ('hls', 'dash'):
        return ()
    try:
        text = sample.decode('utf-8-sig')
        if protocol == 'hls':
            variants, audio = hls_master([line.strip() for line in text.splitlines() if line.strip()])
            rows = []
            for index, (height, rate, _, group, width) in enumerate(variants[:16]):
                tracks = [row for row in audio if group and row.get('GROUP-ID') == group]
                for track_index, track in enumerate(tracks[:5] or [{}]):
                    key = f'hls-{index}-{track_index}' if track else f'hls-{index}'
                    rows.append((key, width, height, rate, True, True if track else None,
                                 display_text(track.get('NAME') or track.get('LANGUAGE'), 40)))
        elif protocol == 'dash':
            _, period = dash_root(text)
            rows = [
                (f'dash-{kind}-{index}', numeric(rep.get('width', adaptation.get('width'))), height, rate,
                 kind == 'video', kind == 'audio', display_text(adaptation.get('lang'), 40))
                for kind in ('video', 'audio')
                for index, (height, rate, adaptation, rep) in enumerate(dash_choices(period, kind)[:12])
            ][:16]
    except (MediaError, UnicodeError, ValueError, ET.ParseError):
        return ()
    return tuple({
        'variant_id': key, 'format_id': key, 'protocol': protocol,
        'width': width or None, 'height': height or None, 'bitrate': rate or None,
        'video_available': video, 'audio_available': audio, 'audio_track': language or None,
    } for key, width, height, rate, video, audio, language in rows[:24])

def resolve(fetch, url, folder, quality=0, depth=0, *, source_id=None, variant_id=None, show_options=False,
            media_only=False):
    if depth > 2:
        raise MediaError('Çok fazla iç içe kaynak.', 'FORMAT_UNSUPPORTED')
    dest = folder / f'input{depth}.bin'
    final, mime, _ = fetch.read(url, dest, purpose='source')
    if blocked_page_path(final) or provider_for(final).policy == 'subscription':
        raise MediaError('Kaynak giriş veya abonelik sayfasına yönlendirdi.', 'ACCESS_RESTRICTED')
    with dest.open('rb') as source:
        sample = source.read(SAMPLE_LIMIT)
    kind = source_kind(sample, mime)
    fetch.event(event='resolution', protocol=kind)
    if kind == 'html':
        if media_only:
            raise MediaError('Seçilen akış bir dosya yerine web sayfası döndürdü.', 'SOURCE_NOT_FOUND')
        if dest.stat().st_size > HTML_LIMIT:
            raise MediaError('HTML sayfası boyut sınırını aşıyor.', 'SIZE_LIMIT')
        page = dest.read_bytes()
        dest.unlink()
        resolver = HtmlResolver(fetch)
        resolver.discover(final, page, depth)
        candidate = resolver.choose(source_id)
        if show_options and not source_id and len(candidate.variants) > 1:
            raise SelectionRequired([candidate])
        if variant_id:
            variant = next((row for row in candidate.variants if row['variant_id'] == variant_id), None)
            if variant is None:
                raise MediaError('Seçilen kaynak biçimi güncellendi.', 'SOURCE_NOT_FOUND')
            quality = variant.get('height') or quality
        return resolve(fetch, candidate.url, folder, quality, depth + 1, media_only=True,
                       variant_id=variant_id if candidate.protocol in ('hls', 'dash') else None)
    if kind in ('hls', 'dash'):
        if dest.stat().st_size > MANIFEST_LIMIT:
            raise MediaError('Yayın listesi boyut sınırını aşıyor.', 'SIZE_LIMIT')
        try:
            text = dest.read_text(encoding='utf-8-sig')
        except UnicodeError:
            raise MediaError('Yayın listesi metin olarak okunamadı.', 'MEDIA_INVALID') from None
        finally:
            dest.unlink()
        if show_options or source_id or variant_id:
            media = MediaSource(url, 'Yayın listesi', 'manifest', kind, sampled_variants(kind, text.encode()))
            if source_id and source_id != media.source_id:
                raise MediaError('Seçilen kaynak artık sayfada bulunmuyor.', 'SOURCE_NOT_FOUND')
            if show_options and not source_id and media.variants:
                raise SelectionRequired([media])
            if variant_id:
                variant = next((row for row in media.variants if row['variant_id'] == variant_id), None)
                if not variant:
                    raise MediaError('Seçilen kaynak biçimi güncellendi.', 'SOURCE_NOT_FOUND')
                quality = variant['height'] or quality
        fetch.start_transfer()
        try:
            if kind == 'hls':
                return get_hls(fetch, final, text, dest, quality, selection=variant_id)
            return get_dash(fetch, final, text, folder, quality, selection=variant_id)
        except (ValueError, OverflowError, UnicodeError, ET.ParseError):
            raise MediaError('Yayın listesinin biçimi geçersiz; parçalar teslim edilmedi.', 'MEDIA_INVALID') from None
    if kind == 'segment':
        raise MediaError('Tek yayın parçası tam video değildir.', 'FORMAT_UNSUPPORTED')
    if kind not in ('direct', 'probe'):
        raise MediaError('Kaynak geçerli bir medya dosyası içermiyor.', 'MEDIA_INVALID')
    if source_id:
        raise MediaError('Seçilen kaynak artık sayfada bulunmuyor.', 'SOURCE_NOT_FOUND')
    return [dest]


FORMATS = {
    'mp4': (['-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac'], 'video/mp4'),
    'webm': (['-c:v', 'libvpx-vp9', '-deadline', 'realtime', '-cpu-used', '8', '-pix_fmt', 'yuv420p', '-c:a', 'libopus'], 'video/webm'),
    'mkv': (['-c', 'copy'], 'video/x-matroska'),
    'mp3': (['-vn', '-c:a', 'libmp3lame'], 'audio/mpeg'),
    'm4a': (['-vn', '-c:a', 'aac'], 'audio/mp4'),
}
AUDIO_FORMATS = {'mp3', 'm4a'}


def track_duration(meta, kind):
    return meta[kind + '_duration'] or meta['duration']


def convert(inputs, folder, fmt, max_bytes, quality=0, *, update=lambda **kw: None, cancelled=lambda: False,
            timeout=180):
    ensure_active(cancelled)
    update(state='processing', stage='Medya akışları doğrulanıyor', progress=None, speed=None, eta=None)
    metadata = [probe(path, cancelled=cancelled) for path in inputs]
    video = next((i for i, meta in enumerate(metadata) if meta['video']), None)
    audio = next((i for i, meta in enumerate(metadata) if meta['audio'] and not meta['video']),
                 next((i for i, meta in enumerate(metadata) if meta['audio']), None))
    if fmt in AUDIO_FORMATS and audio is None:
        raise MediaError('Kaynakta ses akışı yok. Video biçimi seç.', 'FORMAT_UNSUPPORTED')
    if fmt not in AUDIO_FORMATS and video is None:
        raise MediaError('Kaynakta video yok; ses biçimi seç.', 'FORMAT_UNSUPPORTED')

    video_duration = track_duration(metadata[video], 'video') if video is not None and fmt not in AUDIO_FORMATS else 0
    audio_duration = track_duration(metadata[audio], 'audio') if audio is not None else 0
    expected = max(video_duration, audio_duration)
    if video is not None and audio is not None and video != audio and video_duration and audio_duration:
        if abs(video_duration - audio_duration) > max(1, expected * 0.03):
            raise MediaError('Ayrı ses ve video akışlarının süreleri uyuşmuyor.', 'MEDIA_INVALID')

    args = [
        'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-y', '-max_alloc', '67108864',
        '-filter_threads', '1', '-filter_complex_threads', '1', '-progress', 'pipe:1', '-nostats',
    ]
    output = folder / ('download.' + fmt)
    for path, meta in zip(inputs, metadata):
        input_options = MOV_NO_REFERENCES if (meta['container'] or '').startswith('mov,') else ()
        args += ['-threads', '1', *INPUT_FLAGS, *input_options, '-i', str(Path(path).resolve(strict=True))]
    if video is not None and fmt not in AUDIO_FORMATS:
        args += ['-map', f'{video}:V:0']
    if audio is not None:
        args += ['-map', f'{audio}:a:0']
    args += ['-map_metadata', '-1', '-map_chapters', '-1']
    codec = list(FORMATS[fmt][0])
    resize = bool(quality and video is not None and metadata[video]['height'] > quality and fmt not in AUDIO_FORMATS)
    if fmt == 'mp4' and not resize and metadata[video]['video'] == 'h264' and metadata[video]['pixel_format'] == 'yuv420p':
        if audio is None or metadata[audio]['audio'] == 'aac':
            codec = ['-c', 'copy']
    if fmt == 'webm' and not resize and metadata[video]['video'] in ('vp8', 'vp9', 'av1'):
        if audio is None or metadata[audio]['audio'] in ('vorbis', 'opus'):
            codec = ['-c', 'copy']
    if fmt == 'm4a' and metadata[audio]['audio'] == 'aac':
        codec = ['-vn', '-c:a', 'copy']
    if fmt == 'mkv' and resize:
        codec = ['-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'copy']
    if resize:
        args += ['-vf', f'scale=-2:{quality}']
    args += codec + ['-threads', '1', '-fs', str(max_bytes + 1)]
    if fmt == 'mp4':
        args += ['-movflags', '+faststart']

    update(state='processing', stage='Dosya hazırlanıyor', progress=None)

    def report(stamp):
        if expected and 0 < stamp < expected:
            update(progress=min(99.9, round(stamp / expected * 100, 1)))

    try:
        run(args + [str(output.resolve())], timeout=timeout, cancelled=cancelled, on_progress=report)
        update(state='verifying', stage='İndirilecek dosya doğrulanıyor', progress=None)
        ensure_active(cancelled)
        if not output.is_file() or output.stat().st_size == 0:
            raise MediaError('Medya motoru indirilebilir bir dosya üretmedi.', 'OUTPUT_INVALID')
        if output.stat().st_size >= max_bytes:
            raise MediaError('Çıktı boyutu sınırı aşıldı.', 'SIZE_LIMIT')
        try:
            result = probe(output, cancelled=cancelled)
        except MediaError as error:
            if error.code != 'MEDIA_INVALID':
                raise
            raise MediaError('Hazırlanan dosya doğrulama kontrolünden geçemedi.', 'OUTPUT_INVALID') from None
        if (fmt not in AUDIO_FORMATS and not result['video']) or (audio is not None and not result['audio']):
            raise MediaError('Hazırlanan dosyada beklenen ses veya video akışı eksik.', 'OUTPUT_INVALID')
        if expected and result['duration'] + max(0.5, expected * 0.02) < expected:
            raise MediaError('Çıktı süresi eksik; dosya teslim edilmedi.', 'OUTPUT_INVALID')
        if not result['duration']:
            raise MediaError('Hazırlanan dosyanın geçerli bir süresi yok.', 'METADATA_INCOMPLETE')
        return output, result
    except BaseException:
        output.unlink(missing_ok=True)
        raise
