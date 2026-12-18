"""Seed two demo schedules. Safe to re-run (name conflicts are no-ops).

Usage: python -m scripts.seed
"""

from __future__ import annotations

from app import service
from app.db import SessionLocal

SCHEDULES = [
    {
        "name": "nightly-etl",
        "cron_expr": "0 2 * * *",
        "payload": {"job": "etl", "source": "telemetry"},
        "misfire_policy": "run_once",
        "max_attempts": 3,
        "retry_base_seconds": 300,
    },
    {
        "name": "cache-warmup",
        "cron_expr": "*/15 6-22 * * 1-5",
        "payload": {"job": "cache-warmup"},
        "misfire_policy": "skip",
        "max_attempts": 2,
        "retry_base_seconds": 60,
    },
]


def main() -> None:
    db = SessionLocal()
    try:
        for spec in SCHEDULES:
            try:
                schedule = service.create_schedule(db, **spec)
                print(f"created {schedule.name} next={schedule.next_run_at}")
            except service.ConflictError:
                print(f"exists  {spec['name']} (skipped)")
    finally:
        db.close()


if __name__ == "__main__":
    main()
