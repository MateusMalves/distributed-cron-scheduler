from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator


def to_naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC).isoformat()


class ScheduleCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    cron_expr: str = Field(min_length=1, max_length=120)
    payload: dict[str, Any] = Field(default_factory=dict)
    misfire_policy: str = "skip"
    max_attempts: int = 3
    retry_base_seconds: int = 60
    enabled: bool = True


class ScheduleUpdate(BaseModel):
    cron_expr: str | None = Field(default=None, min_length=1, max_length=120)
    payload: dict[str, Any] | None = None
    misfire_policy: str | None = None
    max_attempts: int | None = None
    retry_base_seconds: int | None = None


class ScheduleOut(BaseModel):
    id: int
    name: str
    cron_expr: str
    payload: dict[str, Any]
    enabled: bool
    misfire_policy: str
    max_attempts: int
    retry_base_seconds: int
    next_run_at: str | None
    last_run_at: str | None
    created_at: str | None
    updated_at: str | None

    @classmethod
    def from_model(cls, s: Any) -> ScheduleOut:
        return cls(
            id=s.id,
            name=s.name,
            cron_expr=s.cron_expr,
            payload=s.payload or {},
            enabled=s.enabled,
            misfire_policy=s.misfire_policy,
            max_attempts=s.max_attempts,
            retry_base_seconds=s.retry_base_seconds,
            next_run_at=iso_utc(s.next_run_at),
            last_run_at=iso_utc(s.last_run_at),
            created_at=iso_utc(s.created_at),
            updated_at=iso_utc(s.updated_at),
        )


class RunOut(BaseModel):
    id: int
    schedule_id: int
    schedule_name: str | None = None
    trigger: str
    scheduled_for: str | None
    status: str
    attempt: int
    available_at: str | None
    worker_id: str | None
    lease_token: str | None = None
    lease_expires_at: str | None
    started_at: str | None
    finished_at: str | None
    error: str | None
    payload: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_model(cls, r: Any, *, include_lease_token: bool = False) -> RunOut:
        return cls(
            id=r.id,
            schedule_id=r.schedule_id,
            schedule_name=r.schedule.name if r.schedule else None,
            trigger=r.trigger,
            scheduled_for=iso_utc(r.scheduled_for),
            status=r.status,
            attempt=r.attempt,
            available_at=iso_utc(r.available_at),
            worker_id=r.worker_id,
            # The token is a capability: only the claiming worker gets it.
            lease_token=r.lease_token if include_lease_token else None,
            lease_expires_at=iso_utc(r.lease_expires_at),
            started_at=iso_utc(r.started_at),
            finished_at=iso_utc(r.finished_at),
            error=r.error,
            payload=(r.schedule.payload or {}) if r.schedule else {},
        )


class TickRequest(BaseModel):
    # Optional clock override for deterministic operations/tests. This is
    # a trusted internal service; protect it with API_KEY in real use.
    now: datetime | None = None

    @field_validator("now")
    @classmethod
    def _naive(cls, v: datetime | None) -> datetime | None:
        return to_naive_utc(v)


class ClaimRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=120)
    lease_seconds: int = 300
    now: datetime | None = None

    @field_validator("now")
    @classmethod
    def _naive(cls, v: datetime | None) -> datetime | None:
        return to_naive_utc(v)


class HeartbeatRequest(BaseModel):
    lease_token: str = Field(min_length=1)
    extend_seconds: int = 300
    now: datetime | None = None

    @field_validator("now")
    @classmethod
    def _naive(cls, v: datetime | None) -> datetime | None:
        return to_naive_utc(v)


class CompleteRequest(BaseModel):
    lease_token: str = Field(min_length=1)
    now: datetime | None = None

    @field_validator("now")
    @classmethod
    def _naive(cls, v: datetime | None) -> datetime | None:
        return to_naive_utc(v)


class FailRequest(BaseModel):
    lease_token: str = Field(min_length=1)
    error: str = Field(default="", max_length=2000)
    now: datetime | None = None

    @field_validator("now")
    @classmethod
    def _naive(cls, v: datetime | None) -> datetime | None:
        return to_naive_utc(v)
