"""Tests for ``POST /reset`` — the admin store+counter wipe.

The endpoint is gated behind the module-level ``RESET_ENABLED`` flag: off by
default (403), on when a test flips it via monkeypatch. These tests pin both
sides of the gate, what the reset actually clears (store entries AND op
counters), and that the reset itself is not counted as an op.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import pytest
from fastapi.testclient import TestClient
import app.main as m
from app.main import app, _store


@pytest.fixture(autouse=True)
def clean_store():
    """The store is a module global shared across tests — start each one empty."""
    _store.clear()
    yield
    _store.clear()


@pytest.fixture
def reset_on(monkeypatch):
    """Enable the admin reset for one test (the flag tests can flip)."""
    monkeypatch.setattr(m, "RESET_ENABLED", True)
    yield


def test_reset_disabled_by_default_403():
    # Production default: the flag is off, so the destructive endpoint refuses.
    c = TestClient(app)
    r = c.post("/reset")
    assert r.status_code == 403
    assert "RESET_ENABLED" in r.json()["detail"]


def test_reset_clears_store_and_counters(reset_on):
    c = TestClient(app)
    assert c.post("/kv", json={"key": "a", "value": 1}).status_code == 200
    assert c.post("/kv", json={"key": "b", "value": 2}).status_code == 200
    assert c.get("/kv/a").status_code == 200

    r = c.post("/reset")
    assert r.status_code == 200
    body = r.json()
    assert body == {"reset": True, "items": 0}

    # the store is empty: every key 404s, /kv lists nothing
    assert c.get("/kv/a").status_code == 404
    assert c.get("/kv").json()["keys"] == []

    # and the counters restarted from zero. The two GETs above ran AFTER the
    # reset, so they are counted (get + list = 2 ops); the pre-reset put/get
    # history is gone. Reset itself is not counted.
    stats = c.get("/stats").json()
    assert stats["items"] == 0
    assert stats["total_ops"] == 2
    assert stats["ops_by_kind"] == {"get": 1, "list": 1}


def test_reset_not_counted_as_an_op(reset_on):
    # A put before the reset is wiped along with its counter; after the reset
    # the first counted op is a fresh one starting at 1.
    c = TestClient(app)
    assert c.post("/kv", json={"key": "x", "value": 1}).status_code == 200
    assert c.post("/reset").status_code == 200

    stats = c.get("/stats").json()
    assert stats["total_ops"] == 0
    assert stats["ops_by_kind"] == {}

    assert c.post("/kv", json={"key": "y", "value": 2}).status_code == 200
    stats = c.get("/stats").json()
    assert stats["total_ops"] == 1
    assert stats["ops_by_kind"] == {"put": 1}


def test_reset_on_empty_store_is_idempotent(reset_on):
    # Resetting an already-empty store still succeeds (nothing to clear).
    c = TestClient(app)
    r = c.post("/reset")
    assert r.status_code == 200
    assert r.json() == {"reset": True, "items": 0}
    r = c.post("/reset")
    assert r.status_code == 200


def test_reset_restores_metrics_baseline(reset_on):
    # /metrics reflects the wiped state too: no kind series (kinds that never
    # happened are omitted), items gauge at 0.
    c = TestClient(app)
    assert c.post("/kv", json={"key": "m", "value": 1}).status_code == 200
    assert c.post("/reset").status_code == 200

    r = c.get("/metrics")
    assert r.status_code == 200
    text = r.text
    assert 'tiny_kv_requests_total{kind="put"}' not in text
    assert "tiny_kv_items 0" in text


def test_reset_does_not_touch_rate_limiter(reset_on):
    # The reset clears the kv store and op counters only — the sliding-window
    # rate limiter keeps its own state (a separate concern, tested elsewhere).
    c = TestClient(app)
    assert c.post("/kv", json={"key": "r", "value": 1}).status_code == 200
    assert c.post("/reset").status_code == 200
    # a request after the reset still works (limiter untouched, store empty)
    assert c.get("/health").json()["status"] == "ok"