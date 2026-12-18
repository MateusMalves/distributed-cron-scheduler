# Distributed Cron Scheduler

A cron scheduling service where schedules are materialised into **leased
runs** that any number of workers can claim safely. Built with FastAPI,
SQLAlchemy and Alembic; SQLite for local development, PostgreSQL in CI
and Docker Compose.

The interesting part is not CRUD — it is the two loops that make cron
safe to run on more than one replica:

- **Tick** materialises due occurrences into run rows and advances each
  schedule's `next_run_at`. Every occurrence has a unique dedup key
  (`sched:<id>:<scheduled_for>`), so replaying a tick after a crash
  cannot create the same run twice.
- **Claim** hands pending runs to workers under a time-boxed lease with
  a secret token. On PostgreSQL the row is taken with
  `FOR UPDATE SKIP LOCKED`, so concurrent workers never receive the
  same run. A worker that dies simply lets its lease expire; the run
  becomes claimable again (or dead-letters if that was its last attempt).

## Features

- Five-field cron parser written from scratch: wildcards, ranges,
  lists, steps (`*/15`, `9-17/2`, `5/20`), month/weekday names,
  `0`/`7` Sunday, aliases (`@daily`, `@weekly`, ...), and the classic
  day-of-month/day-of-week **OR** rule when both are restricted.
  Impossible expressions (`0 0 31 4 *`) are rejected at creation time.
  Next-occurrence search walks day by day, so leap-day and yearly
  schedules resolve fast.
- **Misfire policies** for downtime: `skip` drops missed occurrences,
  `run_once` materialises a single catch-up run for the latest miss.
  A single due occurrence always runs under either policy.
- **Retries with exponential backoff** (`retry_base_seconds * 2^(attempt-1)`,
  capped at 1h) and dead-lettering after `max_attempts` — including
  attempts consumed by expired leases.
- Heartbeat to extend a lease, manual trigger (works while paused,
  does not move `next_run_at`), pause/resume without catch-up bursts,
  occurrence preview, and run/schedule stats.
- Lease tokens are capabilities: only the claiming worker receives the
  token; plain run reads never expose it. Wrong or expired tokens get
  `409`.
- Optional `X-API-Key` guard on mutating endpoints (set `API_KEY`).

## API

| Method | Path | Description |
|---|---|---|
| `POST` | `/schedules` | Create a schedule (validates the cron expression) |
| `GET` | `/schedules`, `/schedules/{id}` | List / fetch schedules |
| `PATCH` | `/schedules/{id}` | Update expression, payload, policy, retries |
| `POST` | `/schedules/{id}/pause` · `/resume` | Pause / resume (no burst on resume) |
| `POST` | `/schedules/{id}/trigger` | Create a manual run now |
| `GET` | `/schedules/{id}/preview?count=5&after=...` | Next occurrences, no writes |
| `POST` | `/tick` | Materialise due occurrences (call from cron/systemd timer) |
| `POST` | `/runs/claim` | Claim the oldest available run under a lease (`204` if none) |
| `POST` | `/runs/{id}/heartbeat` | Extend the lease |
| `POST` | `/runs/{id}/complete` · `/fail` | Finish, or fail into backoff/dead-letter |
| `GET` | `/runs?status=&schedule_id=` · `/runs/{id}` | Inspect runs |
| `GET` | `/stats` · `/health` | Counts, next due time, liveness |

`tick`, `claim`, `heartbeat`, `complete` and `fail` accept an optional
`now` field — a clock override that makes operations and tests
deterministic. This is a trusted internal service; protect it with
`API_KEY` before exposing it anywhere.

## Run locally

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/alembic upgrade head          # SQLite by default
.venv/bin/python -m scripts.seed        # two demo schedules, idempotent
.venv/bin/uvicorn app.main:app --reload
```

Then drive it:

```bash
curl -X POST localhost:8000/schedules -H 'content-type: application/json' \
  -d '{"name":"nightly-etl","cron_expr":"0 2 * * *","misfire_policy":"run_once"}'
curl -X POST localhost:8000/tick -H 'content-type: application/json' -d '{}'
curl -X POST localhost:8000/runs/claim -H 'content-type: application/json' \
  -d '{"worker_id":"worker-1","lease_seconds":300}'
```

Or with PostgreSQL:

```bash
docker compose up --build   # API on :8012, API_KEY=dev-key
```

## Tests

```bash
.venv/bin/ruff check app tests scripts migrations
.venv/bin/python -m pytest -q   # 48 tests
```

Coverage highlights: cron semantics (steps, names, DOM/DOW OR rule,
leap day, short months, impossible expressions), tick idempotency,
both misfire policies, lease expiry reclaim and dead-lettering,
backoff timing, claim ordering, token non-exposure, and the API-key
guard. CI additionally runs Alembic migrations and the full suite
against PostgreSQL 16.

## Design notes and limitations

- **UTC only.** All stored datetimes are naive UTC; cron expressions
  are evaluated in UTC. Per-schedule timezones (and DST) are out of
  scope — convert at the edges.
- **Minute granularity.** No seconds field; occurrences are
  minute-aligned.
- **At-least-once execution.** A worker can die after doing the work
  but before completing the run, so jobs must be idempotent. The
  lease makes duplicate *claims* impossible, not duplicate *effects*.
- **Tick is external.** The service does not run its own timer loop;
  call `POST /tick` from cron, a systemd timer, or your orchestrator.
  Multiple concurrent ticks are safe (dedup keys), and multiple
  workers are safe (`SKIP LOCKED` on PostgreSQL; on SQLite, writes
  serialise).
- Payloads are opaque JSON handed to the worker in the claim response;
  there is no built-in executor.
