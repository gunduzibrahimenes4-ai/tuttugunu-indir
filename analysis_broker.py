"""Çözümleyicinin tek dış ağ kapısı. Kimlik bilgisi kabul etmeyen GET/HEAD."""
from contextlib import contextmanager
from dataclasses import dataclass
import base64
import http.client
import secrets
import socket
import ssl
import threading
import time
from urllib.parse import urljoin

from media import Fetcher, MediaError, PinnedHTTPS, ensure_active
from resolver_wire import UnixService


MAX_RESPONSE = 1536 * 1024
MAX_REQUESTS = 64
MAX_TOTAL = 16 * 1024**2
MAX_SECONDS = 40
REDIRECTS = {301, 302, 303, 307, 308}
COPY_HEADERS = {
    "access-control-allow-origin", "access-control-allow-credentials", "access-control-expose-headers",
    "cache-control", "content-security-policy", "content-type", "cross-origin-embedder-policy",
    "cross-origin-opener-policy", "cross-origin-resource-policy", "permissions-policy",
    "referrer-policy", "x-content-type-options", "x-frame-options",
}


@dataclass
class Permit:
    hosts: frozenset[str]
    deadline: float
    cancelled: object
    requests: int = 0
    received: int = 0


class EgressBroker:
    def __init__(self, path):
        self.path = path
        self.permits = {}
        self.lock = threading.Lock()
        self.server = None
        self.thread = None
        self.context = ssl.create_default_context()

    def start(self):
        self.server = UnixService(self.path, self.handle)
        self.thread = threading.Thread(target=self.server.serve_forever, name="ti-egress", daemon=True)
        self.thread.start()

    def close(self):
        with self.lock:
            self.permits.clear()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()

    @contextmanager
    def allow(self, hosts, deadline, cancelled):
        token = secrets.token_urlsafe(24)
        relative = min(deadline, time.monotonic()+MAX_SECONDS)
        with self.lock:
            self.permits[token] = Permit(frozenset(hosts), relative, cancelled)
        try:
            yield token
        finally:
            with self.lock:
                self.permits.pop(token, None)

    def handle(self, message):
        try:
            token = message.get("permit")
            method = message.get("method")
            url = message.get("url")
            if not isinstance(token, str) or not isinstance(url, str) or method not in ("GET", "HEAD"):
                return {"error": "METHOD_BLOCKED"}
            with self.lock:
                scope = self.permits.get(token)
                if scope is None:
                    return {"error": "PERMIT_EXPIRED"}
                if scope.requests >= MAX_REQUESTS or scope.received >= MAX_TOTAL:
                    return {"error": "ANALYSIS_LIMIT"}
                scope.requests += 1
            maximum = min(MAX_RESPONSE, MAX_TOTAL-scope.received)
            return self._request(scope, url, method, maximum, message.get("sample") is True)
        except MediaError as error:
            return {"error": error.code}
        except ssl.SSLError:
            return {"error": "TLS_ERROR"}
        except socket.gaierror:
            return {"error": "DNS_ERROR"}
        except TimeoutError:
            return {"error": "TIMEOUT"}
        except (OSError, http.client.HTTPException, ValueError):
            return {"error": "NETWORK_ERROR"}

    def _request(self, scope, url, method, maximum, sample):
        ensure_active(scope.cancelled, scope.deadline)
        parsed = Fetcher(scope.hosts, maximum).check(url)
        connection = PinnedHTTPS(parsed.hostname, timeout=min(6, max(.1, scope.deadline-time.monotonic())),
                                 context=self.context)
        body = bytearray()
        response = None
        try:
            target = parsed.path + ("?" + parsed.query if parsed.query else "")
            headers = {"User-Agent": "TuttugunuIndir/1.3", "Accept-Encoding": "identity"}
            connection.request(method, target, headers=headers)
            response = connection.getresponse()
            status = response.status
            if status == 429:
                raise MediaError("Kaynak istek sınırı uyguladı.", "UPSTREAM_RATE_LIMIT")
            selected = {
                name: value for name, value in response.getheaders()
                if name.lower() in COPY_HEADERS and len(value) < 8192
            }
            if status in REDIRECTS:
                destination = response.getheader("Location")
                if not destination:
                    raise MediaError("Yönlendirme eksik.", "HTTP_ERROR")
                selected["Location"] = Fetcher(scope.hosts, maximum).check(
                    urljoin(parsed.geturl(), destination),
                ).geturl()
            encoding = response.getheader("Content-Encoding", "identity").lower()
            lengths = response.headers.get_all("Content-Length", [])
            transfer = response.getheader("Transfer-Encoding")
            if (len(lengths) > 1 or (lengths and (transfer or not lengths[0].isascii()
                    or not lengths[0].isdigit() or len(lengths[0]) > 18))
                    or (transfer and (transfer.lower() != "chunked" or not response.chunked))
                    or encoding != "identity"):
                raise MediaError("Güvenli olmayan HTTP aktarımı.", "HTTP_ERROR")
            expected = int(lengths[0]) if lengths else None
            if method == "HEAD" and expected is not None:
                selected["Content-Length"] = str(expected)
            if sample:
                mime = response.getheader("Content-Type", "").lower()
                sample_bytes = 16384 if mime.startswith(("video/", "audio/", "application/octet-stream")) else 65536
            else:
                sample_bytes = maximum
            capped = min(maximum, sample_bytes)
            if method == "GET" and status in (200, 206):
                if not sample and expected is not None and expected > capped:
                    raise MediaError("Sayfa çözümleme yanıtı çok büyük.", "ANALYSIS_LIMIT")
                while len(body) < capped + (not sample):
                    ensure_active(scope.cancelled, scope.deadline)
                    block = response.read1(min(32768, capped + (not sample)-len(body)))
                    if not block:
                        break
                    scope.received += len(block)
                    body.extend(block)
                if not sample and (len(body) > capped or (expected is not None and len(body) != expected)):
                    raise MediaError("Sayfa çözümleme yanıtı kesildi veya sınırı aştı.", "ANALYSIS_LIMIT")
            return {"status": status, "headers": selected, "body": base64.b64encode(body).decode()}
        finally:
            if response:
                response.close()
            connection.close()
