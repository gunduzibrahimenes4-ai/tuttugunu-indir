"""Tek işçili hazırlama kuyruğu ve oturuma bağlı çıktı deposu."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time

from media import Fetcher, MediaError, SelectionRequired, convert, resolve
from resolvers import resolve_job


LOG = logging.getLogger("ti.jobs")
ACTIVE = {"queued", "resolving", "fetching", "processing", "verifying", "cancelling"}
PENDING = ACTIVE | {"awaiting_selection"}
TERMINAL = {"ready", "failed", "cancelled", "expired"}
STAGES = {
    "queued": "Sıraya alındı",
    "resolving": "Kaynak aranıyor",
    "awaiting_selection": "Medya seçimi bekleniyor",
    "fetching": "Kaynak dosya alınıyor",
    "processing": "Çıktı hazırlanıyor",
    "verifying": "Çıktı doğrulanıyor",
    "ready": "Dosya hazır",
    "failed": "İşlem tamamlanamadı",
    "cancelling": "İptal ediliyor",
    "cancelled": "İşlem iptal edildi",
    "expired": "Dosya süresi doldu",
}
MAX_ACTIVE = 2
MAX_STORED = 12
MAX_IDEMPOTENCY = 256
TTL = 1800
ID = re.compile(r"[a-f0-9]{32}\Z")


class JobError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class JobInput:
    url: str = field(repr=False)
    host: str
    format: str
    quality: int
    show_options: bool = False


@dataclass
class Job:
    owner: str
    view: dict
    request: JobInput | None
    source_id: str | None = None
    variant_id: str | None = None
    sources: tuple = field(default=(), repr=False)
    selected: object = field(default=None, repr=False)
    cancel: threading.Event = field(default_factory=threading.Event)
    leases: int = 0
    diagnostics: list = field(default_factory=list)


class JobStore:
    def __init__(self, root: Path, hosts, limit: int, *, analyzer=None, seconds=180, segments=500):
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if root.is_symlink() or not root.is_dir():
            raise RuntimeError("Uygulamaya ayrılmış bir veri dizini gerekli.")
        if os.name != "nt":
            root.chmod(0o700)
        self.root = root
        self.hosts = hosts
        self.limit = limit
        self.seconds, self.segments = seconds, segments
        self.analyzer = analyzer
        self.lock = threading.RLock()
        self.jobs: dict[str, Job] = {}
        self.idempotency = {}
        self.pool = None
        self.dispatching = False
        self.stop = threading.Event()
        self.janitor = None
        self.lease = self._lock_storage()
        self.database = root / "jobs.sqlite3"
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, owner TEXT, view TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('session_key', ?)", (secrets.token_hex(32),))
            self.session_key = bytes.fromhex(db.execute("SELECT value FROM settings WHERE key='session_key'").fetchone()[0])
            records = db.execute("SELECT id, owner, view FROM jobs").fetchall()
        for jid, owner, raw in records:
            if not ID.fullmatch(jid):
                continue
            job = Job(owner, json.loads(raw), None)
            self.jobs[jid] = job
            if job.view["state"] in PENDING:
                self._clean(jid)
                self._finish(job, "failed", "INTERRUPTED", "Sunucu yeniden başladı. Bağlantıyı tekrar gönder.")
            elif job.view["state"] == "ready" and not self._output_path(job).is_file():
                self._finish(job, "expired", "DOWNLOAD_EXPIRED", "Dosya artık sunucuda bulunmuyor.")
            else:
                job.view["can_retry"] = False
        self.purge()
        for entry in root.iterdir():
            if ID.fullmatch(entry.name) and entry.name not in self.jobs:
                self._clean(entry.name)

    def _lock_storage(self):
        handle = (self.root / "worker.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError("CONFIG_ERROR: Veri dizini başka bir uygulama işçisi tarafından kullanılıyor.") from None
        return handle

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.database, timeout=3)) as db, db:
            yield db

    def _persist(self, job):
        # Kaynak URL'leri, seçim oturumları ve teknik olaylar yalnız bellekte kalır.
        view = {key: val for key, val in job.view.items() if key != "candidates"}
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?, ?)",
                       (view["id"], job.owner, json.dumps(view, ensure_ascii=False)))

    def _change(self, job, state=None, **values):
        if state and state != job.view["state"]:
            job.view.update(state=state, stage=STAGES[state])
            values.setdefault("progress", None)
            values.setdefault("speed", None)
            values.setdefault("eta", None)
        now = time.time()
        job.view.update(values, updated_at=now, updated=now)

    def _finish(self, job, state, code=None, message=None, **values):
        job.sources = ()
        job.selected = None
        self._change(job, state, finished_at=time.time(), expires_at=time.time() + TTL,
                     error_code=code, safe_message=message, error=message,
                     can_retry=job.request is not None and state in {"failed", "cancelled"},
                     candidates=[], **values)
        self._persist(job)

    def _clean(self, jid):
        path = self.root / jid
        try:
            if path.is_symlink():
                path.unlink()
            elif path.exists():
                shutil.rmtree(path)
        except OSError:
            LOG.warning("Geçici iş dizini temizlenemedi")
            return False
        return True

    def _remove(self, jid):
        if not self._clean(jid):
            return False
        with self._db() as db:
            db.execute("DELETE FROM jobs WHERE id=?", (jid,))
        self.jobs.pop(jid, None)
        self.idempotency = {key: val for key, val in self.idempotency.items() if val[1] != jid}
        return True

    def purge(self):
        now = time.time()
        with self.lock:
            for jid, job in list(self.jobs.items()):
                if job.leases or job.view["expires_at"] > now:
                    continue
                if job.view["state"] == "awaiting_selection":
                    job.request = None
                    self._clean(jid)
                    self._finish(job, "expired", "DOWNLOAD_EXPIRED", "Medya seçimi için ayrılan süre doldu.")
                elif job.view["state"] == "ready" and self._clean(jid):
                    job.request = None
                    self._finish(job, "expired", "DOWNLOAD_EXPIRED", "Dosyanın saklama süresi doldu.")
                elif job.view["state"] in {"failed", "cancelled", "expired"}:
                    self._remove(jid)

    def start(self):
        with self.lock:
            if self.janitor and self.janitor.is_alive():
                return
            if self.lease is None:
                self.lease = self._lock_storage()
            self.stop.clear()
            self.janitor = threading.Thread(target=self._janitor, name="ti-cleanup", daemon=True)
            self.janitor.start()

    def _janitor(self):
        while not self.stop.wait(10):
            try:
                self.purge()
            except (OSError, sqlite3.Error):
                LOG.warning("Geçici dosya temizliği tamamlanamadı")

    def shutdown(self):
        self.stop.set()
        with self.lock:
            for job in self.jobs.values():
                if job.view["state"] == "queued":
                    job.request = None
                    self._finish(job, "failed", "INTERRUPTED", "Sunucu kapanırken iş durdu. Bağlantıyı tekrar gönder.")
                elif job.view["state"] in ACTIVE:
                    job.cancel.set()
            pool, self.pool = self.pool, None
        if pool:
            pool.shutdown(wait=True)
        if self.janitor:
            self.janitor.join(timeout=2)
        LOG.info("İş özeti: %s", self.metrics())
        with self.lock:
            if self.lease:
                self.lease.close()
                self.lease = None

    def _owned(self, owner, jid):
        job = self.jobs.get(jid)
        if job is None or job.owner != owner:
            raise JobError(404, "JOB_NOT_FOUND", "İşlem bulunamadı. Oturumu veya bağlantıyı kontrol et.")
        return job

    def list(self, owner):
        with self.lock:
            return [self._public_view(job) for job in reversed(list(self.jobs.values())) if job.owner == owner]

    def get(self, owner, jid):
        with self.lock:
            return self._public_view(self._owned(owner, jid))

    def _public_view(self, job):
        view = dict(job.view)
        if view["started_at"]:
            view["elapsed_seconds"] = round(max(0, (view["finished_at"] or time.time()) - view["started_at"]))
        if view["state"] != "ready":
            return view
        if view["expires_at"] <= time.time() or not self._output_path(job).is_file():
            view.update(state="expired", stage=STAGES["expired"], error_code="DOWNLOAD_EXPIRED",
                        safe_message="Dosya artık sunucuda bulunmuyor. Bağlantıyı yeniden gönder.")
        return view

    def _capacity(self, owner):
        active = sum(job.view["state"] in ACTIVE for job in self.jobs.values())
        owned_pending = sum(job.owner == owner and job.view["state"] in PENDING for job in self.jobs.values())
        if active >= MAX_ACTIVE or owned_pending >= MAX_ACTIVE:
            raise JobError(429, "QUEUE_FULL", "İşlem sırası dolu. Mevcut işlemlerden biri bitince tekrar dene.")

    def _schedule(self):
        if self.pool is None:
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ti-media")
        if not self.dispatching:
            self.dispatching = True
            self.pool.submit(self._drain)

    def _drain(self):
        while True:
            with self.lock:
                jid = next((jid for jid, job in self.jobs.items() if job.view["state"] == "queued"), None)
                if jid is None or self.stop.is_set():
                    self.dispatching = False
                    return
            try:
                self._work(jid)
            except (OSError, sqlite3.Error):
                with self.lock:
                    self._clean(jid)
                    if job := self.jobs.get(jid):
                        message = "İşlem bilgisi depolanamadı. Biraz sonra yeniden dene."
                        self._change(job, "failed", error_code="INSUFFICIENT_STORAGE", error=message,
                                     safe_message=message, finished_at=time.time(), expires_at=time.time()+TTL)
                        LOG.error("İşlem kaydı depolanamadı (iz %s)", job.view["trace_id"])

    def submit(self, owner, request, key=None, retry_of=None):
        fingerprint = hashlib.sha256(
            json.dumps([request.url, request.format, request.quality, request.show_options]).encode()
        ).hexdigest()
        with self.lock:
            if key and (prior := self.idempotency.get((owner, key))):
                if fingerprint != prior[0]:
                    raise JobError(409, "DUPLICATE_REQUEST", "Aynı istek anahtarı farklı bir bağlantıyla kullanıldı.")
                return dict(self.jobs[prior[1]].view)
            if key and len(self.idempotency) >= MAX_IDEMPOTENCY:
                raise JobError(429, "QUEUE_FULL", "İstek kaydı kapasitesi dolu. Biraz sonra yeniden dene.")
            for job in self.jobs.values():
                if job.owner == owner and job.request == request and job.view["state"] in PENDING:
                    if key:
                        self.idempotency[owner, key] = fingerprint, job.view["id"]
                    return dict(job.view)
                if retry_of and job.owner == owner and job.view.get("retry_of") == retry_of:
                    return dict(job.view)
            if self.stop.is_set():
                raise JobError(503, "QUEUE_FULL", "Sunucu kapanıyor. Biraz sonra yeniden dene.")
            self._capacity(owner)
            if len(self.jobs) >= MAX_STORED:
                raise JobError(429, "QUEUE_FULL", "Saklama kapasitesi dolu. Eski işlemleri temizleyip yeniden dene.")
            retained = sum(job.view.get("output_size") or 0 for job in self.jobs.values()
                           if job.view["state"] == "ready")
            if retained + 3*self.limit > 5*self.limit:
                raise JobError(503, "INSUFFICIENT_STORAGE", "Dosya kotası dolu. Hazır dosyalardan birini sil.")
            if shutil.disk_usage(self.root).free < 4 * self.limit:
                raise JobError(503, "INSUFFICIENT_STORAGE", "Geçici depolama yetersiz. Eski dosyaları kaldır.")
            jid = secrets.token_hex(16)
            now = time.time()
            view = dict(id=jid, kind="download", trace_id=secrets.token_hex(8), host=request.host,
                        format=request.format, output_format=request.format, requested_quality=request.quality,
                        state="queued", stage=STAGES["queued"], created_at=now, updated_at=now, updated=now,
                        started_at=None, finished_at=None, bytes=0, bytes_received=0, bytes_total=None,
                        speed=None, eta=None, progress=None, actual_quality=None, output_size=None,
                        output_filename=None, output_duration=None, expires_at=now+TTL, error_code=None,
                        safe_message=None, can_retry=False, retry_of=retry_of, candidates=[])
            job = Job(owner, view, request)
            self._persist(job)
            self.jobs[jid] = job
            if key:
                self.idempotency[owner, key] = fingerprint, jid
            self._schedule()
            return dict(view)

    def select(self, owner, jid, source_id, variant_id=None):
        with self.lock:
            job = self._owned(owner, jid)
            if job.view["state"] != "awaiting_selection":
                if job.source_id == source_id and job.variant_id == variant_id and job.view["state"] in ACTIVE | {"ready"}:
                    return dict(job.view)
                raise JobError(409, "SELECTION_UNAVAILABLE", "Bu işlem için medya seçimi açık değil.")
            if job.view["expires_at"] <= time.time():
                raise JobError(410, "DOWNLOAD_EXPIRED", "Medya seçimi için ayrılan süre doldu.")
            option = next((row for row in job.view["candidates"] if source_id == row["source_id"]), None)
            if option is None or (variant_id and not any(variant["variant_id"] == variant_id
                                for variant in option.get("variants", ()))):
                raise JobError(400, "SOURCE_NOT_FOUND", "Seçilen medya bu işlemde bulunamadı.")
            if sum(item.view["state"] in ACTIVE for item in self.jobs.values()) >= MAX_ACTIVE:
                raise JobError(429, "QUEUE_FULL", "İşlem sırası dolu. Biraz sonra tekrar dene.")
            job.source_id = source_id
            job.variant_id = variant_id
            job.selected = next((candidate for candidate in job.sources if candidate.source_id == source_id), None)
            job.sources = ()
            self._change(job, "queued", candidates=[])
            self._persist(job)
            self._schedule()
            return dict(job.view)

    def cancel_job(self, owner, jid):
        with self.lock:
            job = self._owned(owner, jid)
            state = job.view["state"]
            if state in {"cancelling", "cancelled"}:
                return dict(job.view)
            if state not in PENDING:
                raise JobError(409, "CANCEL_UNAVAILABLE", "Bu işlem artık iptal edilemez.")
            job.cancel.set()
            if state in {"queued", "awaiting_selection"}:
                self._clean(jid)
                self._finish(job, "cancelled", "CANCELLED", "Dosya hazırlama durduruldu.")
            else:
                self._change(job, "cancelling")
                self._persist(job)
            return dict(job.view)

    def retry(self, owner, jid):
        with self.lock:
            job = self._owned(owner, jid)
            if not job.view["can_retry"] or job.request is None:
                raise JobError(409, "RETRY_UNAVAILABLE", "Bağlantıyı formdan yeniden gönder.")
            return self.submit(owner, job.request, retry_of=jid)

    def delete(self, owner, jid):
        with self.lock:
            job = self._owned(owner, jid)
            if job.view["state"] not in TERMINAL or job.leases:
                raise JobError(409, "JOB_BUSY", "Dosya kullanılıyor. İşlemin bitmesini bekle.")
            if not self._remove(jid):
                raise JobError(503, "INSUFFICIENT_STORAGE", "Dosya henüz silinemedi. Biraz sonra tekrar dene.")
            return {"ok": True}

    def _output_path(self, job):
        return self.root / job.view["id"] / ("download." + job.view["format"])

    def acquire(self, owner, jid, playback):
        with self.lock:
            job = self._owned(owner, jid)
            view = job.view
            if view["state"] == "expired" or (view["state"] == "ready" and view["expires_at"] <= time.time()):
                raise JobError(410, "DOWNLOAD_EXPIRED", "Dosyanın süresi doldu. Bağlantıyı yeniden gönder.")
            if view["state"] != "ready":
                raise JobError(409, "OUTPUT_NOT_READY", "Dosya henüz hazır değil.")
            if playback and not view.get("playable"):
                raise JobError(409, "PLAYER_ERROR", "Bu dosya biçimi tarayıcı ön izlemesinde açılamıyor.")
            path = self._output_path(job)
            if not path.is_file() or path.is_symlink():
                raise JobError(410, "DOWNLOAD_EXPIRED", "Dosya artık sunucuda bulunmuyor.")
            if sum(item.leases for item in self.jobs.values()) >= 12 or sum(
                item.leases for item in self.jobs.values() if item.owner == owner
            ) >= 4:
                raise JobError(429, "RATE_LIMIT", "Aynı anda çok fazla dosya aktarılıyor. Biraz sonra yeniden dene.")
            job.leases += 1
            return dict(view), path

    def release(self, jid):
        with self.lock:
            if job := self.jobs.get(jid):
                job.leases = max(0, job.leases-1)

    def diagnostic(self, owner, jid):
        with self.lock:
            job = self._owned(owner, jid)
            view = job.view
            fields = ("id", "trace_id", "host", "state", "created_at", "started_at", "finished_at",
                      "bytes_received", "bytes_total", "format", "requested_quality", "actual_quality",
                      "meta", "error_code", "safe_message")
            report = {key: view.get(key) for key in fields}
            report["olaylar"] = list(job.diagnostics)
            if view.get("started_at") and view.get("finished_at"):
                report["islem_suresi_saniye"] = round(max(0, view["finished_at"]-view["started_at"]), 2)
            return report

    def metrics(self):
        with self.lock:
            return {state: sum(job.view["state"] == state for job in self.jobs.values()) for state in STAGES}

    def _report(self, job, **values):
        with self.lock:
            if job.cancel.is_set():
                return
            if "bytes" in values:
                values["bytes_received"] = values["bytes"]
            state = values.pop("state", None)
            current = job.view["state"]
            self._change(job, state if state in ACTIVE - {"cancelling"} else None, **values)
            if job.view["state"] != current:
                self._persist(job)

    def _work(self, jid):
        folder = self.root / jid
        with self.lock:
            job = self.jobs.get(jid)
            if job is None or job.view["state"] != "queued":
                return
            request = job.request
            self._change(job, "resolving", started_at=job.view["started_at"] or time.time())
            self._persist(job)

        def update(**values):
            self._report(job, **values)

        error = None
        meta = None
        choices = []
        fetch = Fetcher(self.hosts, self.limit, update, cancelled=job.cancel.is_set, timeout=self.seconds,
                        segment_limit=self.segments)
        try:
            folder.mkdir(mode=0o700)
            inputs = resolve_job(resolve, self.analyzer, fetch, request.url, folder, request.quality,
                                 request.format, job.source_id, job.variant_id, request.show_options, job.selected)
            _, meta = convert(inputs, folder, request.format, self.limit, request.quality,
                              update=update, cancelled=job.cancel.is_set, timeout=self.seconds)
            for source in inputs:
                source.unlink(missing_ok=True)
        except SelectionRequired as exc:
            choices = exc.candidates
            job.sources = exc.sources
        except MediaError as exc:
            error = exc
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                error = MediaError("Geçici depolama yetersiz. Eski dosyaları kaldır.", code="INSUFFICIENT_STORAGE")
            else:
                error = MediaError("Geçici dosya saklanamadı.", code="FFMPEG_ERROR")
        except Exception:
            LOG.error("Medya işi beklenmedik biçimde durdu (iz %s)", job.view["trace_id"])
            error = MediaError("Medya işlenirken beklenmeyen bir hata oluştu.", code="FFMPEG_ERROR")

        with self.lock:
            job.diagnostics = (job.diagnostics + fetch.diagnostics)[-100:]
            if job.cancel.is_set():
                self._clean(jid)
                self._finish(job, "cancelled", "CANCELLED", "Dosya hazırlama durduruldu.")
            elif choices:
                self._clean(jid)
                self._change(job, "awaiting_selection", candidates=choices, expires_at=time.time()+TTL)
                self._persist(job)
            elif error or meta is None:
                self._clean(jid)
                self._finish(job, "failed", getattr(error, "code", "MEDIA_INVALID"),
                             str(error) if error else "Geçerli bir medya dosyası hazırlanamadı.")
            else:
                playable = request.format in {"mp3", "m4a", "webm"} or (
                    request.format == "mp4" and meta.get("video") in {None, "h264"}
                    and meta.get("audio") in {None, "aac", "mp3"}
                )
                self._finish(job, "ready", progress=100, meta=meta, playable=playable,
                             output_size=meta["size"], actual_quality=meta.get("height") or None,
                             output_filename=f"tuttugunu-indir-{jid[:8]}.{request.format}",
                             output_duration=meta["duration"])
