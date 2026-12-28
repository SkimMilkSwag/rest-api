# rest-api

A deliberately minimal **FastAPI** reference service: an in-memory key-value store
with `health`, put, get, and delete endpoints, plus a test suite and a Dockerfile.
The goal is a clean, readable starting point for a real API — not a framework tour.

## Run locally

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Then hit it:

```bash
curl localhost:8000/health

# deep check: counts every entry as-is (expired included), no purge side effect
curl 'localhost:8000/health?deep=1'
curl -X POST localhost:8000/kv -H 'Content-Type: application/json' -d '{"key":"a","value":"1"}'
curl localhost:8000/kv/a

# optional TTL (seconds): the key 404s once it expires
curl -X POST localhost:8000/kv -H 'Content-Type: application/json' -d '{"key":"session","value":"x","ttl":3600}'

# list all stored keys (values omitted, insertion order)
curl localhost:8000/kv

# bare value, no {"key","value"} wrapper — handy for piping into jq/scripts
curl 'localhost:8000/kv/a?raw=1'

# remaining ttl only (no value) — cheap poll for cache clients
curl 'localhost:8000/kv/session?ttl_only=1'
```

### Admin reset (`POST /reset`)

`POST /reset` wipes the store and zeroes the op counters — a known-empty
starting state for tests and fresh deploys. It is gated behind the module-level
`RESET_ENABLED` flag (off by default): with the flag off the endpoint answers
403, so a deployed service never exposes the destructive call by accident.
Tests flip it via `monkeypatch.setattr(m, "RESET_ENABLED", True)`.

```python
import app.main as m
m.RESET_ENABLED = True   # or set it before importing in a dev script
```

The reset itself is *not* counted as an op (the counters are being zeroed —
counting the zeroing would defeat the point), and the rate limiter keeps its
own state untouched.

### Bare-value reads (`?raw=1`)

`GET /kv/{key}?raw=1` returns just the stored value, JSON-encoded, without
the `{"key": ..., "value": ...}` wrapper (and no `ttl` field) — so
`curl 'localhost:8000/kv/a?raw=1' | jq .` parses straight to the value.
Strings stay quoted (they're JSON), objects and arrays pass through
unchanged, and a missing/expired key still 404s as usual.

### Remaining-time probes (`?ttl_only=1`)

`GET /kv/{key}?ttl_only=1` returns only `{"key": ..., "ttl": ...}` — the
value is omitted on purpose, so polling how long a key lives costs nothing
on big payloads. The ttl is seconds remaining (float); permanent entries
report `"ttl": null`. Missing or expired keys 404 like any other GET.

### Request ids (`X-Request-Id`)

Every response carries an `X-Request-Id` header. If you send one, it's
echoed back verbatim (gateways that already assign ids stay correlated end
to end); otherwise the service generates a fresh uuid4 so each request is
still individually addressable in the access log:

```bash
$ curl -sI localhost:8000/health | grep -i x-request-id
X-Request-Id: 6f0c9a3e-1d2b-4f5a-9c8e-7d6b5a4c3f21
```

The id is also stored on `request.state.request_id` for downstream code.

### Idempotent delete (`?purge=1`)

`DELETE /kv/{key}?purge=1` returns 200 even when the key is already gone
(stale TTL, already deleted): the entry is dropped from the store if present,
so `/stats` item counts stay accurate after a retry. Without the flag, a
missing key is `404`. A purge that found nothing still reports
`{"deleted": ..., "purged": true}` to distinguish it from a real delete:

```bash
curl -X DELETE 'localhost:8000/kv/session?purge=1'   # 200 whether or not it existed
```

Interactive docs are at `http://localhost:8000/docs`.

## Docker

```bash
docker build -t tiny-kv .
docker run -p 8000:8000 tiny-kv
```

Or one command via compose (includes a `/health` healthcheck):

```bash
docker compose up --build -d
docker inspect --format '{{.State.Health.Status}}' tiny-kv   # -> healthy
```

## Tests

```bash
python -m pytest tests/ -v
```

## Endpoints

| Method | Path        | Description                     |
|--------|-------------|---------------------------------|
| GET    | /health     | service status (`?deep=1`: read-only store probe) |
| POST   | /kv         | store key/value (optional ttl)  |
| GET    | /kv         | list stored keys                |
| GET    | /kv/{key}   | fetch a value                   |
| PATCH  | /kv/{key}   | shallow-merge into an object    |
| DELETE | /kv/{key}   | remove a key                    |
| POST   | /reset      | admin: wipe store + counters (gated by `RESET_ENABLED`) |
| GET    | /stats      | store size + op counters        |

Every request is rate-limited per client IP (20 req / 60 s sliding window);
over-budget calls get `429` with a `Retry-After` header. `/health` is exempt
so health probes never flap. The limit and window are set in `app/main.py`.

## License

MIT — see [LICENSE](LICENSE).
