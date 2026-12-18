from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    """Naive UTC now. All stored datetimes are naive UTC by convention."""
    return datetime.now(UTC).replace(tzinfo=None)


class Schedule(Base):
    __tablename__ = "schedules"
    __table_args__ = (
        Index("ix_schedules_due", "enabled", "next_run_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    cron_expr: Mapped[str] = mapped_column(String(120))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # "skip": drop missed occurrences after downtime.
    # "run_once": materialise a single catch-up run for the latest miss.
    misfire_policy: Mapped[str] = mapped_column(String(16), default="skip")
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    retry_base_seconds: Mapped[int] = mapped_column(Integer, default=60)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow
    )

    runs: Mapped[list[Run]] = relationship(
        back_populates="schedule", cascade="all, delete-orphan"
    )


class Run(Base):
    """One materialised execution of a schedule.

    Lifecycle: pending -> claimed (leased to a worker) -> succeeded,
    or back to pending with a retry delay, or dead once attempts are
    exhausted (including by lease expiry).
    """

    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("dedup_key", name="uq_runs_dedup_key"),
        Index("ix_runs_claimable", "status", "available_at"),
        Index("ix_runs_lease_expiry", "status", "lease_expires_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_id: Mapped[int] = mapped_column(
        ForeignKey("schedules.id", ondelete="CASCADE"), index=True
    )
    # Idempotency key: "sched:<id>:<scheduled_for>" for cron occurrences,
    # "manual:<uuid>" for operator triggers. Guarantees a tick replayed
    # after a crash cannot create the same occurrence twice.
    dedup_key: Mapped[str] = mapped_column(String(160))
    trigger: Mapped[str] = mapped_column(String(16), default="schedule")
    scheduled_for: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    worker_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow
    )

    schedule: Mapped[Schedule] = relationship(back_populates="runs")
