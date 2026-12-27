"""Tests for ``GET /health?deep=1`` — the read-only store probe.

A deep check counts every entry as-is (expired ones included) and must not
purge, so it can run without mutating the store the way a normal health
probe does. The shallow form keeps its original purge-then-count behaviour.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import pytest
from fastapi.testclient import TestClient
from app.main import app, _store


@pytest.fixture(autouse=True)
def clean_store():
    """The store is a module global shared across tests — start each one empty."""
    _store.clear()
    yield
    _store.clear()


def test_deep_health_reports_items_without_purging(monkeypatch):
    """deep=1 counts expired entries too and leaves them in the store."""
    import app.main as m

    clock = [100.0]
    monkeypatch.setattr(m, "_now", lambda: clock[0])
    c = TestClient(app)
    assert c.post("/kv", json={"key": "gone-soon", "value": 1, "ttl": 5}).status_code == 200
    assert c.post("/kv", json={"key": "stays", "value": 2}).status_code == 200

    clock[0] = 106.0  # 'gone-soon' has expired but not been purged yet

    r = c.get("/health", params={"deep": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["deep"] is True
    # expired entry still counted — no purge side effect
    assert body["items"] == 2

    # the store was NOT mutated by the deep probe: a following shallow
    # /health now purges and reports only the live entry
    r = c.get("/health")
    assert r.json()["items"] == 1


def test_deep_health_on_empty_store():
    c = TestClient(app)
    r = c.get("/health", params={"deep": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["items"] == 0
    assert body["deep"] is True


def test_shallow_health_still_purges(monkeypatch):
    """Default /health keeps its original behaviour: purge expired, then count."""
    import app.main as m

    clock = [100.0]
    monkeypatch.setattr(m, "_now", lambda: clock[0])
    c = TestClient(app)
    assert c.post("/kv", json={"key": "gone-soon", "value": 1, "ttl": 5}).status_code == 200

    clock[0] = 106.0  # expired
    r = c.get("/health")
    body = r.json()
    assert body["items"] == 0  # purged before counting
    assert "deep" not in body  # shallow form has no deep flag


def test_deep_health_does_not_count_as_kv_op():
    """Health probes are liveness checks, not kv ops — /stats counters stay put."""
    import app.main as m

    c = TestClient(app)
    before = dict(m._ops_by_kind)
    total_before = m._ops_total
    assert c.get("/health", params={"deep": 1}).status_code == 200
    assert m._ops_total == total_before
    assert dict(m._ops_by_kind) == before