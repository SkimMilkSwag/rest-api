"""Tests for ``PUT /kv/{key}`` — the POST /kv alias with the key in the path.

The client names the resource in the URL and the body carries only the
payload (``{"value": ...}`` plus an optional ``ttl``); a ``key`` field in
the body is ignored because the path parameter is authoritative. Behaviour
must match POST /kv exactly: same 422 shape for missing/malformed ttl,
same store semantics, same op counting.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from fastapi.testclient import TestClient
from app.main import app


def test_put_alias_stores_value():
    c = TestClient(app)
    r = c.put("/kv/alias1", json={"value": "hello"})
    assert r.status_code == 200
    assert r.json() == {"stored": "alias1", "ttl": None}
    # the value is readable exactly like a POST-stored one
    g = c.get("/kv/alias1")
    assert g.status_code == 200
    assert g.json()["value"] == "hello"
    assert c.delete("/kv/alias1").status_code == 200


def test_put_alias_with_ttl():
    import app.main as m

    c = TestClient(app)
    clock = [100.0]
    m._clock_fn = lambda: clock[0]
    try:
        r = c.put("/kv/alias-ttl", json={"value": "v", "ttl": 3})
        assert r.status_code == 200
        assert r.json()["ttl"] == 3
        # the ttl is honoured on the store, like POST /kv's ttl
        clock[0] = 104.5
        assert c.get("/kv/alias-ttl").status_code == 404
    finally:
        m._clock_fn = __import__("time").monotonic


def test_put_alias_path_key_wins_over_body_key():
    """The path parameter is authoritative; a body 'key' field is ignored."""
    c = TestClient(app)
    r = c.put("/kv/from-path", json={"value": 1, "key": "from-body"})
    assert r.status_code == 200
    assert r.json()["stored"] == "from-path"
    # stored under the path's key, not the body's
    assert c.get("/kv/from-path").status_code == 200
    assert c.get("/kv/from-body").status_code == 404
    assert c.delete("/kv/from-path").status_code == 200


def test_put_alias_missing_value_is_422():
    c = TestClient(app)
    r = c.put("/kv/noval", json={"ttl": 5})
    assert r.status_code == 422
    assert "value" in r.json()["detail"]


def test_put_alias_non_positive_ttl_is_422():
    c = TestClient(app)
    for bad in (0, -1):
        r = c.put("/kv/badttl", json={"value": "v", "ttl": bad})
        assert r.status_code == 422
        assert "positive" in r.json()["detail"]


def test_put_alias_stored_value_replaces_existing():
    c = TestClient(app)
    assert c.post("/kv", json={"key": "overwrite", "value": "old"}).status_code == 200
    r = c.put("/kv/overwrite", json={"value": "new"})
    assert r.status_code == 200
    assert c.get("/kv/overwrite").json()["value"] == "new"
    assert c.delete("/kv/overwrite").status_code == 200


def test_put_alias_counts_as_put_op():
    c = TestClient(app)
    base_total = c.get("/stats").json()["total_ops"]
    assert c.put("/kv/opcount", json={"value": "x"}).status_code == 200
    r = c.get("/stats").json()
    # the alias is a put op for /stats, on top of the baseline
    assert r["total_ops"] >= base_total + 1
    assert r["ops_by_kind"].get("put", 0) >= 1
    assert c.delete("/kv/opcount").status_code == 200
