from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import service
from app.config import settings
from app.cron import CronError, parse_cron
from app.db import get_db
from app.models import Run, Schedule
from app.schemas import (
    ClaimRequest,
    CompleteRequest,
    FailRequest,
    HeartbeatRequest,
    RunOut,
    ScheduleCreate,
    ScheduleOut,
    ScheduleUpdate,
    TickRequest,
    iso_utc,
    to_naive_utc,
)

router = APIRouter()


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    if settings.api_key and x_api_key != settings.api_key:
        raise HTTPException(status_code=401, detail="invalid or missing API key")


def _translate(exc: Exception) -> HTTPException:
    if isinstance(exc, service.NotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, service.ConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, service.ValidationError):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


@router.post(
    "/schedules", status_code=201, dependencies=[Depends(require_api_key)]
)
def create_schedule(
    body: ScheduleCreate, db: Session = Depends(get_db)
) -> ScheduleOut:
    try:
        schedule = service.create_schedule(db, **body.model_dump())
    except Exception as exc:
        raise _translate(exc) from exc
    return ScheduleOut.from_model(schedule)


@router.get("/schedules")
def list_schedules(db: Session = Depends(get_db)) -> list[ScheduleOut]:
    schedules = db.scalars(select(Schedule).order_by(Schedule.name)).all()
    return [ScheduleOut.from_model(s) for s in schedules]


@router.get("/schedules/{schedule_id}")
def get_schedule(
    schedule_id: int, db: Session = Depends(get_db)
) -> ScheduleOut:
    try:
        return ScheduleOut.from_model(service.get_schedule(db, schedule_id))
    except Exception as exc:
        raise _translate(exc) from exc


@router.patch(
    "/schedules/{schedule_id}", dependencies=[Depends(require_api_key)]
)
def update_schedule(
    schedule_id: int, body: ScheduleUpdate, db: Session = Depends(get_db)
) -> ScheduleOut:
    changes = body.model_dump(exclude_none=True)
    try:
        schedule = service.update_schedule(db, schedule_id, changes)
    except Exception as exc:
        raise _translate(exc) from exc
    return ScheduleOut.from_model(schedule)


@router.post(
    "/schedules/{schedule_id}/pause", dependencies=[Depends(require_api_key)]
)
def pause_schedule(
    schedule_id: int, db: Session = Depends(get_db)
) -> ScheduleOut:
    try:
        schedule = service.set_enabled(db, schedule_id, False)
    except Exception as exc:
        raise _translate(exc) from exc
    return ScheduleOut.from_model(schedule)


@router.post(
    "/schedules/{schedule_id}/resume", dependencies=[Depends(require_api_key)]
)
def resume_schedule(
    schedule_id: int, db: Session = Depends(get_db)
) -> ScheduleOut:
    try:
        schedule = service.set_enabled(db, schedule_id, True)
    except Exception as exc:
        raise _translate(exc) from exc
    return ScheduleOut.from_model(schedule)


@router.post(
    "/schedules/{schedule_id}/trigger",
    status_code=201,
    dependencies=[Depends(require_api_key)],
)
def trigger_schedule(
    schedule_id: int, db: Session = Depends(get_db)
) -> RunOut:
    try:
        run = service.trigger_now(db, schedule_id)
    except Exception as exc:
        raise _translate(exc) from exc
    return RunOut.from_model(run)


@router.get("/schedules/{schedule_id}/preview")
def preview_schedule(
    schedule_id: int,
    count: int = Query(default=5, ge=1, le=50),
    after: datetime | None = None,
    db: Session = Depends(get_db),
) -> dict:
    try:
        schedule = service.get_schedule(db, schedule_id)
        expr = parse_cron(schedule.cron_expr)
    except Exception as exc:
        raise _translate(exc) from exc
    from app.models import utcnow

    start = to_naive_utc(after) or utcnow()
    try:
        occurrences = expr.next_n(start, count)
    except CronError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "schedule_id": schedule_id,
        "cron_expr": schedule.cron_expr,
        "occurrences": [iso_utc(o) for o in occurrences],
    }


@router.post("/tick", dependencies=[Depends(require_api_key)])
def tick(body: TickRequest, db: Session = Depends(get_db)) -> dict:
    result = service.tick(db, now=body.now)
    result["now"] = iso_utc(result["now"])
    return result


@router.post(
    "/runs/claim",
    dependencies=[Depends(require_api_key)],
    response_model=None,
)
def claim_run(
    body: ClaimRequest, db: Session = Depends(get_db)
) -> RunOut | Response:
    try:
        run = service.claim(
            db,
            worker_id=body.worker_id,
            lease_seconds=body.lease_seconds,
            now=body.now,
        )
    except Exception as exc:
        raise _translate(exc) from exc
    if run is None:
        return Response(status_code=204)
    return RunOut.from_model(run, include_lease_token=True)


@router.get("/runs")
def list_runs(
    status: str | None = None,
    schedule_id: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[RunOut]:
    stmt = select(Run).order_by(Run.scheduled_for.desc(), Run.id.desc())
    if status:
        stmt = stmt.where(Run.status == status)
    if schedule_id is not None:
        stmt = stmt.where(Run.schedule_id == schedule_id)
    runs = db.scalars(stmt.limit(limit)).all()
    return [RunOut.from_model(r) for r in runs]


@router.get("/runs/{run_id}")
def get_run(run_id: int, db: Session = Depends(get_db)) -> RunOut:
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"run {run_id} not found")
    return RunOut.from_model(run)


@router.post(
    "/runs/{run_id}/heartbeat", dependencies=[Depends(require_api_key)]
)
def heartbeat(
    run_id: int, body: HeartbeatRequest, db: Session = Depends(get_db)
) -> RunOut:
    try:
        run = service.heartbeat(
            db, run_id, body.lease_token, body.extend_seconds, now=body.now
        )
    except Exception as exc:
        raise _translate(exc) from exc
    return RunOut.from_model(run)


@router.post(
    "/runs/{run_id}/complete", dependencies=[Depends(require_api_key)]
)
def complete(
    run_id: int, body: CompleteRequest, db: Session = Depends(get_db)
) -> RunOut:
    try:
        run = service.complete(db, run_id, body.lease_token, now=body.now)
    except Exception as exc:
        raise _translate(exc) from exc
    return RunOut.from_model(run)


@router.post("/runs/{run_id}/fail", dependencies=[Depends(require_api_key)])
def fail(
    run_id: int, body: FailRequest, db: Session = Depends(get_db)
) -> RunOut:
    try:
        run = service.fail(
            db, run_id, body.lease_token, body.error, now=body.now
        )
    except Exception as exc:
        raise _translate(exc) from exc
    return RunOut.from_model(run)


@router.get("/stats")
def stats(db: Session = Depends(get_db)) -> dict:
    result = service.stats(db)
    result["next_due_at"] = iso_utc(result["next_due_at"])
    return result
