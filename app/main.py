"""FastAPI application: a tiny in-memory key-value store with health + echo endpoints."""
import json
import logging
import time
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

from app.middleware import RequestLoggingMiddleware
from app.ratelimit import RateLimitMiddleware, RateLimiter
from app.requestid import RequestIdMiddleware

app = FastAPI(title="tiny-kv", version="0.1.0")

# Admin endpoints (POST /reset) are gated behind this module flag: off by
# default so a deployed service never exposes the destructive reset, on in
# tests (which flip it via monkeypatch) and wherever a dev box wants it.
RESET_ENABLED = False

# sliding-window rate limiter: 20 requests / 60s per client IP; /health is
# exempt so health probes don't flap. Tests replace this instance via the
# module-level `limiter` global below.
limiter = RateLimiter(max_requests=20, window=60.0)
app.add_middleware(RateLimitMiddleware, limiter=limiter)
# request id must run OUTSIDE the logger so the logged line could carry it
# later; added after the logger means it wraps the logging middleware.
app.add_middleware(RequestIdMiddleware)
app.add_middleware(RequestLoggingMiddleware)

# make the access log visible by default (stderr via logging.basicConfig)
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


class KV(BaseModel):
    key: str
    value: Any  # any JSON value (string, object, list, number, ...); objects support PATCH
    ttl: Optional[int] = None  # optional expiry in seconds; omit for a permanent entry


# key -> (value, expires_at). value is any JSON value; expires_at is None for permanent entries.
_store: dict[str, tuple[Any, Optional[float]]] = {}

# request counters since boot; mutated by the counting wrapper below
_ops_total = 0
_ops_by_kind: dict[str, int] = {}


def _bump(kind: str):
    """Record one kv operation (put/get/delete/list/patch) for /stats."""
    global _ops_total
    _ops_total += 1
    _ops_by_kind[kind] = _ops_by_kind.get(kind, 0) + 1


def _now() -> float:
    """Clock used for expiry bookkeeping.

    Delegates to ``_clock_fn`` so tests can swap in a fake clock by rebinding
    that single module global — the endpoints call this function (not
    ``time.monotonic`` directly), and rebinding ``_clock_fn`` takes effect
    immediately because every call resolves it through this module's globals.
    """
    return _clock_fn()


_clock_fn = time.monotonic  # tests: monkeypatch m._clock_fn to control time


def _purge_expired():
    """Drop entries whose ttl has elapsed. Called lazily on reads and deletes."""
    t = _now()
    expired = [k for k, (_, exp) in list(_store.items()) if exp is not None and exp < t]
    for k in expired:
        del _store[k]


@app.get("/health")
def health(deep: bool = Query(False, description="ping the store too: report items without purging expired entries (read-only probe)")):
    if deep:
        # Read-only liveness probe: count every entry as-is, including any
        # whose ttl has elapsed — no purge side effect, so a deep check never
        # mutates the store the way a normal read would.
        return {"status": "ok", "items": len(_store), "deep": True}
    _purge_expired()
    return {"status": "ok", "items": len(_store)}


@app.post("/kv")
def put(item: KV):
    _bump("put")
    return _store_value(item.key, item.value, item.ttl)


@app.put("/kv/{key}")
def put_alias(key: str, body: dict):
    """Alias for POST /kv: store ``body["value"]`` under the path's key.

    Accepts an optional ``ttl`` in the body (same semantics as POST /kv:
    positive integer seconds, omitted = permanent). The path parameter is
    authoritative for the key — a ``key`` field in the body is ignored, which
    is the point of the alias (the client names the resource in the URL and
    the body carries only the payload). Missing or malformed value/ttl
    fields fail with the same 422 shape as POST /kv.
    """
    _bump("put")
    if "value" not in body:
        raise HTTPException(status_code=422, detail='body must contain a "value" field')
    ttl = body.get("ttl")
    if ttl is not None and (not isinstance(ttl, int) or isinstance(ttl, bool) or ttl <= 0):
        raise HTTPException(status_code=422, detail="ttl must be a positive integer (seconds)")
    return _store_value(key, body["value"], ttl)


def _store_value(key: str, value: Any, ttl: Optional[int]) -> dict:
    """Shared write path for POST /kv and PUT /kv/{key}: validate ttl, set expiry, store."""
    if ttl is not None and ttl <= 0:
        raise HTTPException(status_code=422, detail="ttl must be a positive integer (seconds)")
    expires_at = _now() + ttl if ttl is not None else None
    _store[key] = (value, expires_at)
    return {"stored": key, "ttl": ttl}


@app.get("/kv")
def list_kv():
    """Return all stored keys (insertion order, values omitted). Expired entries are purged first."""
    _bump("list")
    _purge_expired()
    return {"keys": list(_store.keys())}


@app.get("/kv/{key}", include_in_schema=True)
def get(key: str, raw: bool = Query(False, description="return the bare value as JSON without the {\"key\",\"value\"} wrapper (for scripting)"), ttl_only: bool = Query(False, description="return only the remaining ttl in seconds ({\"key\":...,\"ttl\":...}); 404 if missing or expired")):
    _bump("get")
    _purge_expired()
    if key not in _store:
        raise HTTPException(status_code=404, detail="key not found")
    value, expires_at = _store[key]
    if ttl_only:
        # Remaining-time probe: the value is omitted on purpose (cheap poll
        # for cache clients that only need to know how long a key lives).
        # Permanent entries have no deadline, so ttl is null.
        out = {"key": key}
        out["ttl"] = None if expires_at is None else max(0.0, expires_at - _now())
        return out
    if raw:
        # The body IS the value — JSON-encoded (strings stay quoted), so
        # `curl ...?raw=1 | jq` parses straight to it. No wrapper, no ttl.
        return Response(content=json.dumps(value), media_type="application/json")
    out = {"key": key, "value": value}
    if expires_at is not None:
        out["ttl"] = max(0.0, expires_at - _now())
    return out


@app.delete("/kv/{key}")
def delete(key: str, purge: bool = Query(False, description="succeed even if the key is already gone (or expired): removes it from the store if present so /stats reflects the removal")):
    _bump("delete")
    _purge_expired()
    if key not in _store:
        if purge:
            # Idempotent delete: the caller wanted the key gone, and it is.
            return {"deleted": key, "purged": True}
        raise HTTPException(status_code=404, detail="key not found")
    del _store[key]
    return {"deleted": key}


@app.patch("/kv/{key}")
def patch(key: str, body: dict):
    """Shallow-merge `body` into the stored value at `key`.

    The stored value must be a JSON object (dict): top-level keys in `body`
    replace any existing ones, and new keys are added — but nested objects are
    REPLACED wholesale, not merged (hence "shallow"). Patching a missing key
    is 404; patching a non-object value is 409. The entry's ttl (if any) is
    preserved.
    """
    _bump("patch")
    _purge_expired()
    if key not in _store:
        raise HTTPException(status_code=404, detail="key not found")
    value, expires_at = _store[key]
    if not isinstance(value, dict):
        kind = type(value).__name__  # 'str', 'list', 'int'...: tell the caller what it hit
        raise HTTPException(status_code=409, detail=f"stored value is a {kind}; cannot merge")
    merged = {**value, **body}  # shallow: body wins on key conflicts, nested replaced
    _store[key] = (merged, expires_at)
    return {"key": key, "value": merged}


@app.post("/reset")
def reset():
    """Admin: clear the store and zero the op counters (gated by RESET_ENABLED).

    The destructive half of a dev/test boot: every entry is dropped and the
    ``/stats`` + ``/metrics`` counters start from zero, so a test run or a
    fresh deploy starts from a known-empty state. Gated behind the module-level
    ``RESET_ENABLED`` flag (off by default): with the flag off the endpoint
    answers 403 instead of wiping, so a deployed service never exposes it by
    accident. The reset itself is NOT counted as an op — the counters are
    being zeroed, and counting the zeroing would defeat the point.
    """
    if not RESET_ENABLED:
        raise HTTPException(status_code=403, detail="reset disabled (set RESET_ENABLED to enable)")
    global _ops_total, _ops_by_kind
    _store.clear()
    _ops_total = 0
    _ops_by_kind = {}
    return {"reset": True, "items": 0}


@app.get("/stats")
def stats():
    """Store size + total kv ops since boot, broken down by kind (put/get/list/delete)."""
    _purge_expired()
    return {
        "items": len(_store),
        "total_ops": _ops_total,
        "ops_by_kind": dict(sorted(_ops_by_kind.items())),
    }


@app.get("/metrics", include_in_schema=True)
def metrics():
    """Prometheus text-format exposition: op counters + store size.

    Rendered by hand (no prometheus_client dependency): counters share the
    ``tiny_kv_`` prefix, and each kv op kind gets its own series with a
    ``kind`` label — kinds that never happened are omitted rather than
    exported as zero. ``items`` is exposed as a gauge after purging expired
    entries, same value /stats reports. Content type is the standard
    ``text/plain; version=0.0.4; charset=utf-8`` so promtool and the
    Prometheus scraper both accept it.
    """
    _purge_expired()
    lines = [
        "# HELP tiny_kv_requests_total kv operations since boot",
        "# TYPE tiny_kv_requests_total counter",
    ]
    for kind in sorted(_ops_by_kind):
        lines.append(f'tiny_kv_requests_total{{kind="{kind}"}} {_ops_by_kind[kind]}')
    if _ops_total:
        lines.append(f"tiny_kv_requests_total {_ops_total}")
    lines += [
        "# HELP tiny_kv_items store entries currently held",
        "# TYPE tiny_kv_items gauge",
        f"tiny_kv_items {len(_store)}",
    ]
    return Response(
        content="\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
