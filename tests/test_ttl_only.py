"""Tests for ``GET /kv/{key}?ttl_only=1`` — the remaining-time probe.

A ttl_only read returns only the key and its remaining ttl (null for
permanent entries), never the value. Missing or expired keys 404 like any
other GET, and the call counts as a get op for /stats.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from fastapi.testclient import TestClient
from app.main import app


def test_ttl_only_returns_remaining_ttl(monkeypatch):
    import app.main as m

    clock = [100.0]
    monkeypatch.setattr(m, "_now", lambda: clock[0])
    c = TestClient(app)
    assert c.post("/kv", json={"key": "probe", "value": {"big": "payload"}, "ttl": 10}).status_code == 200

    r = c.get("/kv/probe", params={"ttl_only": 1})
    assert r.status_code == 200
    body = r.json()
    # key + ttl only — the value is deliberately omitted
    assert set(body.keys()) == {"key", "ttl"}
    assert body["key"] == "probe"
    assert abs(body["ttl"] - 10.0) < 1e-6

    # the remaining time shrinks as the clock advances
    clock[0] = 104.0
    r = c.get("/kv/probe", params={"ttl_only": 1})
    assert abs(r.json()["ttl"] - 6.0) < 1e-6

    # expired entry: 404, same as a normal GET
    clock[0] = 111.0
    r = c.get("/kv/probe", params={"ttl_only": 1})
    assert r.status_code == 404
    assert r.json()["detail"] == "key not found"


def test_ttl_only_permanent_entry_is_null(monkeypatch):
    import app.main as m

    monkeypatch.setattr(m, "_now", lambda: 500.0)
    c = TestClient(app)
    assert c.post("/kv", json={"key": "forever-probe", "value": "x"}).status_code == 200
    r = c.get("/kv/forever-probe", params={"ttl_only": 1})
    assert r.status_code == 200
    body = r.json()
    assert body == {"key": "forever-probe", "ttl": None}


def test_ttl_only_missing_key_404s():
    c = TestClient(app)
    r = c.get("/kv/no-such-probe", params={"ttl_only": 1})
    assert r.status_code == 404
    assert r.json()["detail"] == "key not found"


def test_ttl_only_counts_as_get_op(monkeypatch):
    """A ttl_only probe is still a get op for /stats — only the payload changes."""
    import app.main as m

    monkeypatch.setattr(m, "_now", lambda: 100.0)
    base_get = m._ops_by_kind.get("get", 0)
    c = TestClient(app)
    assert c.post("/kv", json={"key": "opprobe", "value": 1, "ttl": 5}).status_code == 200
    r = c.get("/kv/opprobe", params={"ttl_only": 1})
    assert r.status_code == 200
    assert m._ops_by_kind["get"] >= base_get + 1


def test_ttl_only_ignores_raw_and_value(monkeypatch):
    """ttl_only wins over raw=1: the value never leaks into a ttl probe."""
    import app.main as m

    monkeypatch.setattr(m, "_now", lambda: 0.0)
    c = TestClient(app)
    assert c.post("/kv", json={"key": "combo", "value": "secret", "ttl": 3}).status_code == 200
    r = c.get("/kv/combo", params={"ttl_only": 1, "raw": 1})
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {"key", "ttl"}
    assert "secret" not in str(body)
