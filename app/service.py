"""Scheduling and worker-lease logic.

Two independent loops drive the system, both safe to run from several
replicas at once:

- ``tick`` materialises due cron occurrences into ``Run`` rows and
  advances each schedule's ``next_run_at``. Idempotency comes from the
  unique ``dedup_key`` per occurrence.
- ``claim`` hands pending runs to workers under a time-boxed lease.
  On PostgreSQL the row is taken with ``FOR UPDATE SKIP LOCKED`` so
  concurrent workers never receive the same run; a worker that dies
  simply lets its lease expire and the run becomes claimable again.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.cron import CronError, parse_cron
from app.models import Run, Schedule, utcnow

MAX_RETRY_DELAY_SECONDS = 3600
MISFIRE_POLICIES = ("skip", "run_once")


class NotFoundError(Exception):
    pass


class ConflictError(Exception):
    pass


class ValidationError(Exception):
    pass


def _validate_schedule_fields(
    cron_expr: str, misfire_policy: str, max_attempts: int,
    retry_base_seconds: int
) -> None:
    try:
        parse_cron(cron_expr)
    except CronError as exc:
        raise ValidationError(str(exc)) from exc
    if misfire_policy not in MISFIRE_POLICIES:
        raise ValidationError(
            f"misfire_policy must be one of {MISFIRE_POLICIES}"
        )
    if not 1 <= max_attempts <= 20:
        raise ValidationError("max_attempts must be between 1 and 20")
    if not 1 <= retry_base_seconds <= MAX_RETRY_DELAY_SECONDS:
        raise ValidationError(
            f"retry_base_seconds must be between 1 and {MAX_RETRY_DELAY_SECONDS}"
        )


def create_schedule(
    db: Session,
    *,
    name: str,
    cron_expr: str,
    payload: dict[str, Any] | None = None,
    misfire_policy: str = "skip",
    max_attempts: int = 3,
    retry_base_seconds: int = 60,
    enabled: bool = True,
    now: datetime | None = None,
) -> Schedule:
    now = now or utcnow()
    _validate_schedule_fields(
        cron_expr, misfire_policy, max_attempts, retry_base_seconds
    )
    existing = db.scalar(select(Schedule).where(Schedule.name == name))
    if existing is not None:
        raise ConflictError(f"schedule named {name!r} already exists")
    schedule = Schedule(
        name=name,
        cron_expr=cron_expr.strip(),
        payload=payload or {},
        misfire_policy=misfire_policy,
        max_attempts=max_attempts,
        retry_base_seconds=retry_base_seconds,
        enabled=enabled,
        next_run_at=parse_cron(cron_expr).next_after(now) if enabled else None,
    )
    db.add(schedule)
    db.commit()
    db.refresh(schedule)
    return schedule


def get_schedule(db: Session, schedule_id: int) -> Schedule:
    schedule = db.get(Schedule, schedule_id)
    if schedule is None:
        raise NotFoundError(f"schedule {schedule_id} not found")
    return schedule


def update_schedule(
    db: Session, schedule_id: int, changes: dict[str, Any],
    now: datetime | None = None,
) -> Schedule:
    now = now or utcnow()
    schedule = get_schedule(db, schedule_id)
    merged = {
        "cron_expr": changes.get("cron_expr", schedule.cron_expr),
        "misfire_policy": changes.get("misfire_policy", schedule.misfire_policy),
        "max_attempts": changes.get("max_attempts", schedule.max_attempts),
        "retry_base_seconds": changes.get(
            "retry_base_seconds", schedule.retry_base_seconds
        ),
    }
    _validate_schedule_fields(**merged)
    cron_changed = merged["cron_expr"] != schedule.cron_expr
    for key, value in changes.items():
        setattr(schedule, key, value)
    if cron_changed and schedule.enabled:
        # A new expression restarts from now: no catch-up for the old one.
        schedule.next_run_at = parse_cron(schedule.cron_expr).next_after(now)
    db.commit()
    db.refresh(schedule)
    return schedule


def set_enabled(
    db: Session, schedule_id: int, enabled: bool,
    now: datetime | None = None,
) -> Schedule:
    now = now or utcnow()
    schedule = get_schedule(db, schedule_id)
    schedule.enabled = enabled
    # Resuming recomputes from now so a long pause never bursts.
    schedule.next_run_at = (
        parse_cron(schedule.cron_expr).next_after(now) if enabled else None
    )
    db.commit()
    db.refresh(schedule)
    return schedule


def _materialise(
    db: Session, schedule: Schedule, scheduled_for: datetime, now: datetime
) -> Run | None:
    dedup_key = f"sched:{schedule.id}:{scheduled_for.isoformat()}"
    existing = db.scalar(select(Run).where(Run.dedup_key == dedup_key))
    if existing is not None:
        return None
    run = Run(
        schedule_id=schedule.id,
        dedup_key=dedup_key,
        trigger="schedule",
        scheduled_for=scheduled_for,
        status="pending",
        available_at=now,
    )
    db.add(run)
    schedule.last_run_at = scheduled_for
    return run


def tick(db: Session, now: datetime | None = None, limit: int = 100) -> dict:
    """Materialise due occurrences. At most one run per schedule per tick.

    If several occurrences were missed (downtime), ``skip`` drops them
    all and ``run_once`` creates a single run for the latest miss.
    A single due occurrence always creates its run, under either policy.
    """
    now = now or utcnow()
    due = db.scalars(
        select(Schedule)
        .where(
            Schedule.enabled.is_(True),
            Schedule.next_run_at.is_not(None),
            Schedule.next_run_at <= now,
        )
        .order_by(Schedule.next_run_at)
        .limit(limit)
    ).all()

    created: list[Run] = []
    skipped = 0
    for schedule in due:
        expr = parse_cron(schedule.cron_expr)
        first_missed = schedule.next_run_at
        assert first_missed is not None
        # Walk missed occurrences, keeping the latest; cap the walk so a
        # minutely schedule after a year of downtime stays cheap. Past
        # the cap we only need "more than one missed" plus an advance
        # target, which next_after(now) gives directly.
        latest_missed = first_missed
        missed = 1
        cursor = first_missed
        while missed <= 10_000:
            nxt = expr.next_after(cursor)
            if nxt > now:
                break
            latest_missed = nxt
            missed += 1
            cursor = nxt
        schedule.next_run_at = expr.next_after(now)
        if missed > 1 and schedule.misfire_policy == "skip":
            skipped += missed
            continue
        run = _materialise(
            db, schedule, latest_missed if missed > 1 else first_missed, now
        )
        if run is not None:
            created.append(run)
    db.commit()
    for run in created:
        db.refresh(run)
    return {
        "now": now,
        "schedules_due": len(due),
        "runs_created": len(created),
        "occurrences_skipped": skipped,
        "run_ids": [r.id for r in created],
    }


def trigger_now(
    db: Session, schedule_id: int, now: datetime | None = None
) -> Run:
    """Operator-triggered run. Allowed even while the schedule is paused;
    it does not move ``next_run_at``."""
    now = now or utcnow()
    schedule = get_schedule(db, schedule_id)
    run = Run(
        schedule_id=schedule.id,
        dedup_key=f"manual:{secrets.token_hex(16)}",
        trigger="manual",
        scheduled_for=now,
        status="pending",
        available_at=now,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def _reclaim_expired_leases(db: Session, now: datetime) -> int:
    expired = db.scalars(
        select(Run).where(
            Run.status == "claimed",
            Run.lease_expires_at.is_not(None),
            Run.lease_expires_at <= now,
        )
    ).all()
    for run in expired:
        run.worker_id = None
        run.lease_token = None
        run.lease_expires_at = None
        if run.attempt >= run.schedule.max_attempts:
            run.status = "dead"
            run.finished_at = now
            run.error = "lease expired with no attempts left"
        else:
            # The dead worker already consumed this attempt; the retry
            # is available immediately (the lease was the backoff).
            run.status = "pending"
            run.available_at = now
            run.error = "lease expired; worker presumed dead"
    return len(expired)


def claim(
    db: Session,
    *,
    worker_id: str,
    lease_seconds: int = 300,
    now: datetime | None = None,
) -> Run | None:
    now = now or utcnow()
    if not 5 <= lease_seconds <= 86_400:
        raise ValidationError("lease_seconds must be between 5 and 86400")
    _reclaim_expired_leases(db, now)
    db.flush()  # sessions run with autoflush=False; make reclaims visible
    stmt = (
        select(Run)
        .where(Run.status == "pending", Run.available_at <= now)
        .order_by(Run.scheduled_for, Run.id)
        .limit(1)
    )
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    run = db.scalar(stmt)
    if run is None:
        db.commit()  # persist any lease reclaims
        return None
    run.status = "claimed"
    run.attempt += 1
    run.worker_id = worker_id
    run.lease_token = secrets.token_hex(24)
    run.lease_expires_at = now + timedelta(seconds=lease_seconds)
    run.started_at = now
    run.finished_at = None
    db.commit()
    db.refresh(run)
    return run


def _leased_run(
    db: Session, run_id: int, lease_token: str, now: datetime
) -> Run:
    run = db.get(Run, run_id)
    if run is None:
        raise NotFoundError(f"run {run_id} not found")
    if run.status != "claimed" or run.lease_token != lease_token:
        raise ConflictError("run is not claimed under this lease token")
    if run.lease_expires_at is not None and run.lease_expires_at <= now:
        raise ConflictError("lease has expired")
    return run


def heartbeat(
    db: Session, run_id: int, lease_token: str, extend_seconds: int,
    now: datetime | None = None,
) -> Run:
    now = now or utcnow()
    if not 5 <= extend_seconds <= 86_400:
        raise ValidationError("extend_seconds must be between 5 and 86400")
    run = _leased_run(db, run_id, lease_token, now)
    run.lease_expires_at = now + timedelta(seconds=extend_seconds)
    db.commit()
    db.refresh(run)
    return run


def complete(
    db: Session, run_id: int, lease_token: str,
    now: datetime | None = None,
) -> Run:
    now = now or utcnow()
    run = _leased_run(db, run_id, lease_token, now)
    run.status = "succeeded"
    run.finished_at = now
    run.error = None
    run.lease_token = None
    run.lease_expires_at = None
    db.commit()
    db.refresh(run)
    return run


def fail(
    db: Session, run_id: int, lease_token: str, error: str,
    now: datetime | None = None,
) -> Run:
    """Fail a claimed run: retry with exponential backoff, or dead-letter."""
    now = now or utcnow()
    run = _leased_run(db, run_id, lease_token, now)
    run.error = error[:2000]
    run.lease_token = None
    run.lease_expires_at = None
    run.worker_id = None
    if run.attempt >= run.schedule.max_attempts:
        run.status = "dead"
        run.finished_at = now
    else:
        delay = min(
            MAX_RETRY_DELAY_SECONDS,
            run.schedule.retry_base_seconds * 2 ** (run.attempt - 1),
        )
        run.status = "pending"
        run.available_at = now + timedelta(seconds=delay)
    db.commit()
    db.refresh(run)
    return run


def stats(db: Session) -> dict:
    by_status = dict(
        db.execute(
            select(Run.status, func.count(Run.id)).group_by(Run.status)
        ).all()
    )
    total_schedules = db.scalar(select(func.count(Schedule.id))) or 0
    enabled = (
        db.scalar(
            select(func.count(Schedule.id)).where(Schedule.enabled.is_(True))
        )
        or 0
    )
    next_due = db.scalar(
        select(func.min(Schedule.next_run_at)).where(
            Schedule.enabled.is_(True)
        )
    )
    return {
        "schedules_total": total_schedules,
        "schedules_enabled": enabled,
        "runs_by_status": by_status,
        "next_due_at": next_due,
    }
