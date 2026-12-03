import datetime as dt, os, pytest
os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL", "sqlite:///./test.db")
os.environ.setdefault("JWT_SECRET", "unit-test-secret")
from fastapi.testclient import TestClient
from app import main
from app.main import app, Base, engine, compute_next, tick, worker_pass, SessionLocal
from app.queueing import get_queue
from app.cache import cache_delete_prefix, cache_get, cache_set, consume_user_token

H = {}
BODY = {"type": "SALARY", "title": "Cook salary", "payee_name": "Raju", "amount_minor": 1200000,
        "day_of_month": 5, "remind_time": "09:00", "advance_days": 1}


@pytest.fixture()
def c():
    Base.metadata.drop_all(engine); Base.metadata.create_all(engine)
    main.NOTIFIER.outbox.clear()
    get_queue().ready.clear()
    get_queue().dead.clear()
    client = TestClient(app)
    token = client.post("/v1/auth/signup", json={"user_id": "u1", "password": "test-password"}).json()["access_token"]
    H.clear(); H["Authorization"] = "Bearer " + token
    return client


def test_create_and_get(c):
    r = c.post("/v1/reminders", json=BODY, headers=H)
    assert r.status_code == 201 and r.json()["next_fire_at"]
    assert c.get(f"/v1/reminders/{r.json()['id']}", headers=H).status_code == 200


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="requires TEST_DATABASE_URL pointing to Postgres")
def test_postgres_maximum_amount_minor(c):
    response = c.post("/v1/reminders", json={**BODY, "amount_minor": 10**12}, headers=H)
    assert response.status_code == 201
    assert response.json()["amount_minor"] == 10**12


def test_validation_errors(c):
    r = c.post("/v1/reminders", json={**BODY, "day_of_month": 32, "remind_time": "25:00", "timezone": "Mars/X"}, headers=H)
    assert r.status_code == 422
    e = r.json()["error"]
    assert e["code"] == "VALIDATION_ERROR" and {"day_of_month", "remind_time", "timezone"} <= e["fields"].keys()


def test_other_users_cannot_see(c):
    rid = c.post("/v1/reminders", json=BODY, headers=H).json()["id"]
    token = c.post("/v1/auth/signup", json={"user_id": "u2", "password": "test-password"}).json()["access_token"]
    assert c.get(f"/v1/reminders/{rid}", headers={"Authorization": "Bearer " + token}).status_code == 404


def test_jwt_login_and_reject_bad_token(c):
    login = c.post("/v1/auth/login", json={"user_id": "u1", "password": "test-password"})
    assert login.status_code == 200
    assert c.get("/v1/reminders", headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert c.get("/v1/reminders").status_code == 401


def test_auth_closed_without_jwt_secret(c, monkeypatch):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    response = c.post("/v1/auth/signup", json={"user_id": "secret-missing", "password": "test-password"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUTH_NOT_CONFIGURED"


def test_dashboard_cache_invalidates_on_reminder_write(c):
    first = c.get("/v1/dashboard/upcoming?days=366", headers=H).json()
    assert first["items"] == []
    c.post("/v1/reminders", json=BODY, headers=H)
    second = c.get("/v1/dashboard/upcoming?days=366", headers=H).json()
    assert len(second["items"]) == 1 and second["total_minor"] == 1200000


def test_cache_ttl_and_token_bucket():
    cache_delete_prefix("test-cache:")
    cache_set("test-cache:item", {"value": 1}, ttl=1)
    assert cache_get("test-cache:item") is None  # cache is skipped without Redis
    assert consume_user_token("bucket-test", capacity=2, refill_per_second=0)
    assert consume_user_token("bucket-test", capacity=2, refill_per_second=0)
    assert not consume_user_token("bucket-test", capacity=2, refill_per_second=0)


def test_admin_token_required(c, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "correct-secret")
    assert c.post("/admin/tick").status_code == 401
    assert c.post("/admin/tick", headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert c.post("/admin/tick", headers={"X-Admin-Token": "correct-secret"}).status_code == 200


def test_admin_endpoint_closed_when_unconfigured(c, monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    response = c.post("/admin/tick", headers={"X-Admin-Token": "anything"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ADMIN_NOT_CONFIGURED"


def test_request_id_and_metrics_endpoint(c):
    response = c.get("/healthz", headers={"X-Request-ID": "verify-request-123"})
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "verify-request-123"
    metrics = c.get("/metrics")
    assert metrics.status_code == 200
    assert "reminder_scheduler_lag_seconds" in metrics.text
    assert "reminder_queue_depth" in metrics.text


def test_friendly_root_and_swagger_auth_description(c):
    root = c.get("/", follow_redirects=False)
    assert root.status_code == 307 and root.headers["location"] == "/docs"
    schema = c.get("/openapi.json").json()
    assert schema["info"]["title"] == "Monthly Payment Reminder Demo"
    description = schema["info"]["description"]
    assert "JWT bearer token" in description and "X-User-Id is not trusted" in description
    assert schema["components"]["securitySchemes"]["HTTPBearer"]["type"] == "http"


def test_demo_endpoints_are_hidden_when_disabled(c, monkeypatch):
    monkeypatch.delenv("DEMO_MODE", raising=False)
    r = c.post("/v1/reminders", json=BODY, headers=H).json()
    assert c.post(f"/v1/reminders/{r['id']}/test-fire", headers=H).status_code == 404
    assert c.post("/v1/demo/seed", headers=H).status_code == 404


def test_demo_seed_is_idempotent_and_test_fire_is_visible(c, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    first = c.post("/v1/demo/seed", headers=H)
    second = c.post("/v1/demo/seed", headers=H)
    assert first.status_code == second.status_code == 200
    assert len(first.json()["items"]) == len(second.json()["items"]) == 6
    rows = c.get("/v1/reminders", headers=H).json()["items"]
    assert len(rows) == 6
    reminder = rows[0]
    fired = c.post(f"/v1/reminders/{reminder['id']}/test-fire", headers=H)
    assert fired.status_code == 200 and fired.json()["status"] == "SENT"
    events = c.get(f"/v1/reminders/{reminder['id']}/events", headers=H).json()["items"]
    assert len(events) == 1 and events[0]["status"] == "SENT"
    assert c.post(f"/v1/reminders/{reminder['id']}/test-fire", headers=H).json()["id"] == fired.json()["id"]
    assert len(main.NOTIFIER.outbox) == 0  # demo fires use the console notifier directly


def test_test_fire_is_owner_scoped_and_rate_limited(c, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    reminder = c.post("/v1/reminders", json=BODY, headers=H).json()
    other = c.post("/v1/auth/signup", json={"user_id": "fire-other", "password": "test-password"}).json()
    other_h = {"Authorization": "Bearer " + other["access_token"]}
    assert c.post(f"/v1/reminders/{reminder['id']}/test-fire", headers=other_h).status_code == 404
    rate_user = c.post("/v1/auth/signup", json={"user_id": "fire-rate", "password": "test-password"}).json()
    rate_h = {"Authorization": "Bearer " + rate_user["access_token"]}
    own = c.post("/v1/reminders", json=BODY, headers=rate_h).json()
    statuses = [c.post(f"/v1/reminders/{own['id']}/test-fire", headers=rate_h).status_code for _ in range(11)]
    assert statuses[:10] == [200] * 10
    assert statuses[-1] == 429


def test_signup_and_reminder_caps_are_clear(c, monkeypatch):
    monkeypatch.setenv("MAX_USERS", "1")
    response = c.post("/v1/auth/signup", json={"user_id": "over-cap", "password": "test-password"})
    assert response.status_code == 409 and response.json()["error"]["code"] == "USER_LIMIT_REACHED"
    monkeypatch.setattr(main, "MAX_REMINDERS_PER_USER", 1)
    assert c.post("/v1/reminders", json=BODY, headers=H).status_code == 201
    limited = c.post("/v1/reminders", json={**BODY, "title": "Another"}, headers=H)
    assert limited.status_code == 409 and limited.json()["error"]["code"] == "LIMIT_REACHED"


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="requires TEST_DATABASE_URL pointing to Postgres")
def test_concurrent_postgres_ticks_and_workers_send_once(c):
    import threading

    rid = c.post("/v1/reminders", json=BODY, headers=H).json()["id"]
    now = main.utcnow()
    with SessionLocal() as db:
        reminder = db.get(main.Reminder, rid)
        reminder.next_fire_at = now - dt.timedelta(minutes=1)
        reminder.next_due_date = now.date() + dt.timedelta(days=1)
        db.commit()

    gate = threading.Barrier(2)
    tick_results = []
    def run_tick():
        with SessionLocal() as db:
            gate.wait()
            tick_results.append(tick(db, now=now))
    workers = [threading.Thread(target=run_tick) for _ in range(2)]
    for worker in workers: worker.start()
    for worker in workers: worker.join(timeout=10)
    assert all(not worker.is_alive() for worker in workers)
    assert sum(tick_results) == 1

    with SessionLocal() as db:
        event = db.scalar(__import__("sqlalchemy").select(main.ReminderEvent).where(main.ReminderEvent.reminder_id == rid))
        event_id = event.id
        if not os.getenv("REDIS_URL"):
            assert event.status == "SENT" and event.attempts == 1
            assert len(main.NOTIFIER.outbox) == 1
            return
    gate = threading.Barrier(2)
    results = []
    def deliver():
        with SessionLocal() as db:
            gate.wait()
            results.append(main.process_event(db, event_id, now))
    workers = [threading.Thread(target=deliver) for _ in range(2)]
    for worker in workers: worker.start()
    for worker in workers: worker.join(timeout=10)
    assert all(not worker.is_alive() for worker in workers)
    assert sorted(results) == ["ignored", "sent"]
    assert len(main.NOTIFIER.outbox) == 1


def test_idempotency_key(c):
    h = {**H, "Idempotency-Key": "abc"}
    a = c.post("/v1/reminders", json=BODY, headers=h).json()["id"]
    b = c.post("/v1/reminders", json=BODY, headers=h).json()["id"]
    assert a == b and len(c.get("/v1/reminders", headers=H).json()["items"]) == 1


def test_optimistic_lock_and_recompute(c):
    r = c.post("/v1/reminders", json=BODY, headers=H).json()
    ok = c.patch(f"/v1/reminders/{r['id']}", json={"version": 1, "day_of_month": 10}, headers=H)
    assert ok.status_code == 200 and ok.json()["version"] == 2
    stale = c.patch(f"/v1/reminders/{r['id']}", json={"version": 1, "title": "x"}, headers=H)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "VERSION_CONFLICT"


def test_soft_delete_and_pause(c):
    rid = c.post("/v1/reminders", json=BODY, headers=H).json()["id"]
    assert c.post(f"/v1/reminders/{rid}/pause", headers=H).json()["status"] == "PAUSED"
    assert c.post(f"/v1/reminders/{rid}/resume", headers=H).json()["status"] == "ACTIVE"
    assert c.delete(f"/v1/reminders/{rid}", headers=H).status_code == 204
    assert c.get(f"/v1/reminders/{rid}", headers=H).status_code == 404


def test_month_end_clamp_and_advance():
    fire, due = compute_next(31, "09:00", 0, "Asia/Kolkata", dt.datetime(2027, 2, 1))
    assert due == dt.date(2027, 2, 28)
    assert fire == dt.datetime(2027, 2, 28, 3, 30)          # 09:00 IST = 03:30 UTC
    fire, due = compute_next(1, "09:00", 2, "Asia/Kolkata", dt.datetime(2027, 1, 20))
    assert due == dt.date(2027, 2, 1) and fire.date() == dt.date(2027, 1, 30)


def test_scheduler_fires_once_and_advances(c):
    rid = c.post("/v1/reminders", json=BODY, headers=H).json()["id"]
    with SessionLocal() as db:
        r = db.get(main.Reminder, rid); due_at = r.next_fire_at
        assert tick(db, now=due_at + dt.timedelta(minutes=1)) == 1
        assert tick(db, now=due_at + dt.timedelta(minutes=2)) == 0   # no double send
        assert db.get(main.Reminder, rid).next_fire_at > due_at       # moved to next month
        ev = db.scalar(__import__("sqlalchemy").select(main.ReminderEvent))
        assert ev.status == "SENT" and ev.attempts == 1
        assert ev.status == "SENT" and ev.attempts == 1
        assert worker_pass(db, now=due_at + dt.timedelta(hours=23))["followup_sent"] == 0
        assert worker_pass(db, now=due_at + dt.timedelta(days=1, minutes=1))["followup_sent"] == 1
        assert ev.followup_sent_at == due_at + dt.timedelta(days=1, minutes=1)
    assert len(main.NOTIFIER.outbox) == 2  # initial delivery plus one follow-up
    assert c.post(f"/v1/reminders/{rid}/mark-paid", headers=H).json()["status"] == "PAID"


def test_paid_event_does_not_get_followup(c):
    rid = c.post("/v1/reminders", json=BODY, headers=H).json()["id"]
    with SessionLocal() as db:
        r = db.get(main.Reminder, rid)
        due_at = r.next_fire_at
        tick(db, now=due_at + dt.timedelta(minutes=1))
        worker_pass(db, now=due_at + dt.timedelta(minutes=1))
    assert c.post(f"/v1/reminders/{rid}/mark-paid", headers=H).status_code == 200
    with SessionLocal() as db:
        assert worker_pass(db, now=due_at + dt.timedelta(days=2))["followup_sent"] == 0
    assert len(main.NOTIFIER.outbox) == 1


def test_worker_retries_then_dead_letters(c, monkeypatch):
    rid = c.post("/v1/reminders", json=BODY, headers=H).json()["id"]
    def fail_send(*_):
        raise RuntimeError("temporary provider failure")
    monkeypatch.setattr(main.NOTIFIER, "send", fail_send)
    with SessionLocal() as db:
        r = db.get(main.Reminder, rid)
        due_at = r.next_fire_at
        assert tick(db, now=due_at + dt.timedelta(minutes=1)) == 1
        ev = db.scalar(__import__("sqlalchemy").select(main.ReminderEvent))
        now = due_at + dt.timedelta(minutes=1)
        assert ev.attempts == 1 and ev.status == "QUEUED"
        for attempt in range(2, main.MAX_DELIVERY_ATTEMPTS + 1):
            ev.next_attempt_at = now
            db.commit()
            outcome = worker_pass(db, now=now)
            expected = "failed" if attempt == main.MAX_DELIVERY_ATTEMPTS else "retry"
            assert outcome[expected] == 1
            now += dt.timedelta(seconds=2 ** attempt)
        assert ev.status == "FAILED" and ev.attempts == main.MAX_DELIVERY_ATTEMPTS
    assert list(get_queue().dead) == [ev.id]
