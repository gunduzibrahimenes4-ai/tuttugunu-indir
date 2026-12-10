"""İş API'si, oturum ayrımı, iptal, seçim ve yeniden açma davranışı."""
from pathlib import Path
import threading
import time

from fastapi.testclient import TestClient
import pytest

import app as server
from jobs import JobStore
from test_app import FakeConnection, fake, sample


ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "jobs", server.HOSTS, server.LIMIT)
    monkeypatch.setattr(server, "STORE", store)
    monkeypatch.setattr(server, "RATES", server.RateLimit())
    yield store
    store.shutdown()


def submit(client, host, path="/sample.mp4", **headers):
    return client.post("/api/jobs", headers={**ORIGIN, **headers},
                       json={"url": "https://"+host+path, "format": "mp4", "permitted": True})


def action(client, jid, operation, body=None):
    return client.post(f"/api/jobs/{jid}/{operation}", headers=ORIGIN, json=body or {})


def wait_for(client, jid, *states):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        result = client.get(f"/api/jobs/{jid}")
        assert result.status_code == 200, result.text
        job = result.json()
        if job["state"] in states:
            return job
        time.sleep(0.02)
    pytest.fail(f"İş beklenen duruma ulaşmadı: {job['state']}")


def test_delivery_range_lease_and_expiry(isolated, fake):
    c = TestClient(server.app)
    jid = submit(c, fake).json()["id"]
    job = wait_for(c, jid, "ready")
    assert job["actual_quality"] == 180 and job["progress"] == 100
    file_url = f"/api/jobs/{jid}/file"
    full = c.get(file_url)
    assert full.status_code == 200
    assert full.headers["content-length"] == str(job["output_size"])
    assert "attachment;" in full.headers["content-disposition"]
    assert c.head(file_url).headers["content-length"] == full.headers["content-length"]
    part = c.get(file_url, headers={"Range": "bytes=1-29"})
    assert part.status_code == 206 and part.content == full.content[1:30]
    assert c.get(file_url, headers={"Range": "bytes=999999999-"}).status_code == 416
    entry = isolated.jobs[jid]
    isolated.acquire(entry.owner, jid, False)
    assert action(c, jid, "delete").status_code == 409
    with isolated.lock:
        entry.view["expires_at"] = time.time()-1
    isolated.purge()
    assert (isolated.root/jid).is_dir()
    isolated.release(jid)
    isolated.purge()
    assert c.get(file_url).status_code == 410
    assert c.get(f"/api/jobs/{jid}").json()["state"] == "expired"
    assert action(c, jid, "delete").status_code == 200


def test_session_and_diagnostics(isolated, fake, sample):
    c = TestClient(server.app)
    query = "?yetki=ozel-deger"
    FakeConnection.routes[(fake, "/sample.mp4"+query)] = (sample.read_bytes(),)
    jid = submit(c, fake, "/sample.mp4"+query).json()["id"]
    wait_for(c, jid, "ready")
    diagnostics = c.get(f"/api/jobs/{jid}/diagnostics")
    assert diagnostics.status_code == 200 and "attachment;" in diagnostics.headers["content-disposition"]
    assert "ozel-deger" not in diagnostics.text and "sample.mp4" not in diagnostics.text
    assert diagnostics.json()["meta"]["height"] == 180
    assert "ozel-deger" not in (isolated.database).read_bytes().decode("utf-8", errors="ignore")
    other = TestClient(server.app)
    owner, expiry, signature = c.cookies.get("ti_session").split(".")
    other.cookies.set("ti_session", owner+"."+expiry+"."+("0" if signature[0] != "0" else "1")+signature[1:])
    assert other.get("/api/jobs").json() == []
    assert other.cookies.get("ti_session", domain="testserver.local") != c.cookies.get("ti_session")
    for operation in ("cancel", "retry", "delete", "select"):
        body = {"source_id": "yok"} if operation == "select" else {}
        assert action(other, jid, operation, body).status_code == 404
    assert other.get(f"/api/jobs/{jid}/diagnostics").status_code == 404


def test_bounded_queue_running_cancel_and_retry(isolated, fake, monkeypatch):
    import jobs

    arrived = threading.Event()
    release = threading.Event()
    original = jobs.resolve

    def controlled(fetch, url, *args, **kwargs):
        arrived.set()
        deadline = time.monotonic() + 5
        while not release.wait(0.02) and not fetch.cancelled() and time.monotonic() < deadline:
            pass
        return original(fetch, url, *args, **kwargs)

    monkeypatch.setattr(jobs, "resolve", controlled)
    c = TestClient(server.app)
    first = submit(c, fake, **{"Idempotency-Key": "ornek-1"}).json()
    assert arrived.wait(5)
    assert submit(c, fake, **{"Idempotency-Key": "ornek-1"}).json()["id"] == first["id"]
    assert submit(c, fake, **{"Idempotency-Key": "ornek-2"}).json()["id"] == first["id"]
    assert submit(c, fake, "/page", **{"Idempotency-Key": "ornek-1"}).status_code == 409
    waiting = submit(c, fake, "/page").json()
    assert waiting["state"] == "queued"
    assert submit(c, fake, "/another").status_code == 429
    assert action(c, waiting["id"], "cancel").json()["state"] == "cancelled"
    assert action(c, first["id"], "cancel").status_code == 202
    wait_for(c, first["id"], "cancelled")
    assert submit(c, fake, **{"Idempotency-Key": "ornek-2"}).json()["id"] == first["id"]
    release.set()
    retry = action(c, first["id"], "retry")
    assert retry.status_code == 202
    jid = retry.json()["id"]
    assert jid != first["id"] and action(c, first["id"], "retry").json()["id"] == jid
    wait_for(c, jid, "ready")


def test_source_selection_and_persistence(isolated, fake, sample, monkeypatch):
    c = TestClient(server.app)
    FakeConnection.routes[(fake, "/candidates")] = (
        b'<html><video title="Fragman" src="/sample.mp4"></video>'
        b'<video title="Bolum" src="/other.mp4"></video></html>', "text/html",
    )
    FakeConnection.routes[(fake, "/other.mp4")] = (sample.read_bytes(),)
    jid = submit(c, fake, "/candidates").json()["id"]
    job = wait_for(c, jid, "awaiting_selection")
    assert len(job["candidates"]) == 2
    assert all("https://" not in str(option) for option in job["candidates"])
    assert action(c, jid, "select", {"source_id": "yok"}).status_code == 400
    assert action(c, jid, "select", {"source_id": job["candidates"][1]["source_id"]}).status_code == 202
    wait_for(c, jid, "ready")
    interrupted_id = submit(c, fake, "/candidates").json()["id"]
    wait_for(c, interrupted_id, "awaiting_selection")
    isolated.shutdown()
    restarted = JobStore(Path(isolated.root), server.HOSTS, server.LIMIT)
    monkeypatch.setattr(server, "STORE", restarted)
    assert c.get(f"/api/jobs/{jid}/file").status_code == 200
    incomplete = c.get(f"/api/jobs/{interrupted_id}").json()
    assert incomplete["state"] == "failed" and incomplete["error_code"] == "INTERRUPTED"
    assert not incomplete["can_retry"]
    restarted.shutdown()


def test_storage_single_worker_and_missing_ready_file(isolated, fake, monkeypatch):
    with pytest.raises(RuntimeError, match="başka bir uygulama işçisi"):
        JobStore(isolated.root, server.HOSTS, server.LIMIT)
    c = TestClient(server.app)
    jid = submit(c, fake).json()["id"]
    wait_for(c, jid, "ready")
    (isolated.root/jid/"download.mp4").unlink()
    isolated.shutdown()
    restarted = JobStore(isolated.root, server.HOSTS, server.LIMIT)
    monkeypatch.setattr(server, "STORE", restarted)
    try:
        assert c.get(f"/api/jobs/{jid}").json()["state"] == "expired"
        assert c.get(f"/api/jobs/{jid}/file").status_code == 410
    finally:
        restarted.shutdown()


def test_submit_errors_are_localized(isolated, fake):
    c = TestClient(server.app)
    assert c.get("/api/jobs", headers={"Host": "example.test"}).status_code == 403
    assert c.post("/api/jobs", headers=ORIGIN, json={"url": "kısa"}).json()["detail"]["code"] == "INVALID_URL"
    assert c.post("/api/jobs", headers={**ORIGIN, "Content-Type": "application/json"},
                  content=b" " * 8193).status_code == 413
    assert submit(c, "www.exxen.com").json()["detail"]["code"] == "HOST_NOT_ALLOWED"
