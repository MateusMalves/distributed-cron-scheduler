from datetime import datetime, timedelta

from app import service
from app.models import Schedule

T0 = datetime(2026, 12, 18, 10, 0)  # a Friday


def make_schedule(db, name="nightly-etl", cron="0 2 * * *", **kw):
    return service.create_schedule(
        db, name=name, cron_expr=cron, now=T0, **kw
    )


def force_due(db, schedule, when):
    schedule.next_run_at = when
    db.commit()


# --- schedules -----------------------------------------------------------


def test_create_schedule_computes_next_run(client):
    resp = client.post(
        "/schedules",
        json={"name": "nightly-etl", "cron_expr": "0 2 * * *",
              "payload": {"job": "etl"}},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["enabled"] is True
    assert body["next_run_at"] is not None
    assert body["next_run_at"].endswith("02:00:00+00:00")


def test_create_schedule_rejects_bad_cron_and_duplicate_name(client):
    bad = client.post(
        "/schedules", json={"name": "x", "cron_expr": "0 0 31 4 *"}
    )
    assert bad.status_code == 422
    ok = client.post("/schedules", json={"name": "x", "cron_expr": "@daily"})
    assert ok.status_code == 201
    dup = client.post("/schedules", json={"name": "x", "cron_expr": "@daily"})
    assert dup.status_code == 409


def test_create_schedule_rejects_bad_policy(client):
    resp = client.post(
        "/schedules",
        json={"name": "x", "cron_expr": "@daily", "misfire_policy": "burst"},
    )
    assert resp.status_code == 422


def test_pause_and_resume(client, db_session):
    schedule = make_schedule(db_session)
    paused = client.post(f"/schedules/{schedule.id}/pause")
    assert paused.json()["enabled"] is False
    assert paused.json()["next_run_at"] is None
    resumed = client.post(f"/schedules/{schedule.id}/resume")
    assert resumed.json()["enabled"] is True
    assert resumed.json()["next_run_at"] is not None


def test_preview(client, db_session):
    schedule = make_schedule(db_session, cron="0 9 * * MON")
    resp = client.get(
        f"/schedules/{schedule.id}/preview",
        params={"count": 2, "after": "2026-12-18T00:00:00Z"},
    )
    assert resp.status_code == 200
    assert resp.json()["occurrences"] == [
        "2026-12-21T09:00:00+00:00",
        "2026-12-28T09:00:00+00:00",
    ]


def test_update_cron_recomputes_next_run(db_session):
    schedule = make_schedule(db_session)
    updated = service.update_schedule(
        db_session, schedule.id, {"cron_expr": "*/30 * * * *"}, now=T0
    )
    assert updated.next_run_at == T0 + timedelta(minutes=30)


def test_missing_schedule_404(client):
    assert client.get("/schedules/999").status_code == 404
    assert client.post("/schedules/999/pause").status_code == 404


# --- tick / misfire ------------------------------------------------------


def test_tick_materialises_due_run_once(db_session):
    schedule = make_schedule(db_session, cron="0 * * * *")
    force_due(db_session, schedule, T0)
    first = service.tick(db_session, now=T0)
    assert first["runs_created"] == 1
    assert first["occurrences_skipped"] == 0
    # Replaying the same tick creates nothing new.
    second = service.tick(db_session, now=T0)
    assert second["runs_created"] == 0
    assert schedule.next_run_at == T0 + timedelta(hours=1)


def test_tick_misfire_skip_drops_missed(db_session):
    schedule = make_schedule(db_session, cron="0 * * * *",
                             misfire_policy="skip")
    force_due(db_session, schedule, T0)
    result = service.tick(db_session, now=T0 + timedelta(hours=5))
    assert result["runs_created"] == 0
    assert result["occurrences_skipped"] == 6  # 10:00 .. 15:00
    assert schedule.next_run_at == T0 + timedelta(hours=6)


def test_tick_misfire_run_once_creates_latest(db_session):
    schedule = make_schedule(db_session, cron="0 * * * *",
                             misfire_policy="run_once")
    force_due(db_session, schedule, T0)
    result = service.tick(db_session, now=T0 + timedelta(hours=5))
    assert result["runs_created"] == 1
    run = service.claim(db_session, worker_id="w1", now=T0 + timedelta(hours=5))
    assert run.scheduled_for == T0 + timedelta(hours=5)


def test_tick_ignores_paused_schedules(db_session):
    schedule = make_schedule(db_session, cron="0 * * * *")
    force_due(db_session, schedule, T0)
    service.set_enabled(db_session, schedule.id, False, now=T0)
    assert service.tick(db_session, now=T0)["runs_created"] == 0


def test_manual_trigger_works_while_paused_and_keeps_schedule(db_session):
    schedule = make_schedule(db_session)
    service.set_enabled(db_session, schedule.id, False, now=T0)
    run = service.trigger_now(db_session, schedule.id, now=T0)
    assert run.trigger == "manual"
    assert run.status == "pending"
    assert schedule.next_run_at is None


# --- claim / lease lifecycle ---------------------------------------------


def due_run(db, **kw):
    schedule = make_schedule(db, cron="0 * * * *", **kw)
    force_due(db, schedule, T0)
    service.tick(db, now=T0)
    return schedule


def test_claim_complete_happy_path(db_session):
    due_run(db_session)
    run = service.claim(db_session, worker_id="w1", now=T0)
    assert run.status == "claimed"
    assert run.attempt == 1
    assert run.lease_token
    # Nothing left for a second worker.
    assert service.claim(db_session, worker_id="w2", now=T0) is None
    done = service.complete(db_session, run.id, run.lease_token, now=T0)
    assert done.status == "succeeded"
    assert done.lease_token is None


def test_claim_returns_204_when_empty(client):
    resp = client.post("/runs/claim", json={"worker_id": "w1"})
    assert resp.status_code == 204


def test_wrong_lease_token_conflicts(db_session):
    due_run(db_session)
    run = service.claim(db_session, worker_id="w1", now=T0)
    try:
        service.complete(db_session, run.id, "not-the-token", now=T0)
        raise AssertionError("expected ConflictError")
    except service.ConflictError:
        pass


def test_heartbeat_extends_lease(db_session):
    due_run(db_session)
    run = service.claim(db_session, worker_id="w1", lease_seconds=60, now=T0)
    later = T0 + timedelta(seconds=50)
    beat = service.heartbeat(
        db_session, run.id, run.lease_token, 60, now=later
    )
    assert beat.lease_expires_at == later + timedelta(seconds=60)


def test_expired_lease_is_reclaimed_by_another_worker(db_session):
    due_run(db_session)
    first = service.claim(db_session, worker_id="dead", lease_seconds=60, now=T0)
    dead_token = first.lease_token
    after_expiry = T0 + timedelta(seconds=61)
    second = service.claim(db_session, worker_id="w2", now=after_expiry)
    assert second.id == first.id
    assert second.attempt == 2
    assert second.worker_id == "w2"
    # The dead worker's token no longer works.
    try:
        service.complete(
            db_session, first.id, dead_token, now=after_expiry
        )
        raise AssertionError("expected ConflictError")
    except service.ConflictError:
        pass


def test_expired_lease_with_no_attempts_left_dead_letters(db_session):
    due_run(db_session, max_attempts=1)
    service.claim(db_session, worker_id="dead", lease_seconds=60, now=T0)
    result = service.claim(
        db_session, worker_id="w2", now=T0 + timedelta(seconds=61)
    )
    assert result is None
    runs = db_session.query(service.Run).all()
    assert runs[0].status == "dead"
    assert "lease expired" in runs[0].error


def test_fail_retries_with_exponential_backoff_then_dead(db_session):
    due_run(db_session, max_attempts=3, retry_base_seconds=60)
    run = service.claim(db_session, worker_id="w1", now=T0)
    failed = service.fail(db_session, run.id, run.lease_token, "boom", now=T0)
    assert failed.status == "pending"
    assert failed.available_at == T0 + timedelta(seconds=60)
    assert failed.error == "boom"
    # Not claimable before the backoff elapses.
    assert service.claim(
        db_session, worker_id="w1", now=T0 + timedelta(seconds=59)
    ) is None
    t1 = T0 + timedelta(seconds=60)
    run = service.claim(db_session, worker_id="w1", now=t1)
    assert run.attempt == 2
    failed = service.fail(db_session, run.id, run.lease_token, "boom2", now=t1)
    assert failed.available_at == t1 + timedelta(seconds=120)
    t2 = t1 + timedelta(seconds=120)
    run = service.claim(db_session, worker_id="w1", now=t2)
    dead = service.fail(db_session, run.id, run.lease_token, "boom3", now=t2)
    assert dead.status == "dead"
    assert dead.finished_at == t2


def test_claim_order_is_oldest_first(db_session):
    first = make_schedule(db_session, name="a", cron="0 * * * *")
    second = make_schedule(db_session, name="b", cron="30 * * * *")
    force_due(db_session, first, T0)
    force_due(db_session, second, T0 - timedelta(minutes=30))
    service.tick(db_session, now=T0)
    run = service.claim(db_session, worker_id="w1", now=T0)
    assert run.schedule_id == second.id


# --- API surface ----------------------------------------------------------


def test_full_flow_over_http(client, db_session):
    schedule = make_schedule(db_session, cron="0 * * * *",
                             payload={"job": "etl"})
    force_due(db_session, schedule, T0)
    tick = client.post("/tick", json={"now": T0.isoformat() + "Z"})
    assert tick.json()["runs_created"] == 1

    claim = client.post(
        "/runs/claim",
        json={"worker_id": "w1", "now": T0.isoformat() + "Z"},
    )
    assert claim.status_code == 200
    run = claim.json()
    assert run["payload"] == {"job": "etl"}
    assert run["lease_token"]

    # Lease token is not exposed on plain reads.
    fetched = client.get(f"/runs/{run['id']}").json()
    assert fetched["lease_token"] is None

    done = client.post(
        f"/runs/{run['id']}/complete",
        json={"lease_token": run["lease_token"],
              "now": T0.isoformat() + "Z"},
    )
    assert done.json()["status"] == "succeeded"

    stats = client.get("/stats").json()
    assert stats["schedules_enabled"] == 1
    assert stats["runs_by_status"] == {"succeeded": 1}


def test_api_key_required_when_configured(client, monkeypatch):
    from dataclasses import replace

    from app import api

    monkeypatch.setattr(
        api, "settings", replace(api.settings, api_key="secret-key")
    )
    denied = client.post(
        "/schedules", json={"name": "x", "cron_expr": "@daily"}
    )
    assert denied.status_code == 401
    allowed = client.post(
        "/schedules",
        json={"name": "x", "cron_expr": "@daily"},
        headers={"X-API-Key": "secret-key"},
    )
    assert allowed.status_code == 201
    # Reads stay open.
    assert client.get("/schedules").status_code == 200


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_schedule_count_in_db(db_session):
    make_schedule(db_session)
    assert db_session.query(Schedule).count() == 1
