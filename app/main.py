"""Monthly payment reminder service: FastAPI + SQLAlchemy (Postgres in prod, SQLite for quick runs).
All datetimes are stored as naive UTC."""
import calendar, os, threading, time, datetime as dt, base64, hashlib, hmac, json, secrets
from contextlib import asynccontextmanager
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import (BigInteger, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint,
                        create_engine, func, select, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.queueing import get_queue
from app.notifiers import ConsoleNotifier, configured_notifier
from app.cache import cache_delete_prefix, cache_get, cache_set, consume_user_token
from app.observability import RequestIdMiddleware, increment, render_metrics, set_scheduler_lag

DB_URL = os.getenv("DATABASE_URL", "sqlite:///./reminders.db")
MAX_REMINDERS_PER_USER = 50
engine = create_engine(DB_URL, connect_args={"check_same_thread": False} if DB_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


# ---------------- models ----------------
class Base(DeclarativeBase):
    pass


class UserAccount(Base):
    __tablename__ = "users"
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(256))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def jwt_secret() -> str:
    secret = os.getenv("JWT_SECRET")
    if not secret:
        raise HTTPException(503, "JWT authentication is not configured", headers={"X-Code": "AUTH_NOT_CONFIGURED"})
    return secret


def issue_token(uid: str) -> str:
    header = _b64(b'{"alg":"HS256","typ":"JWT"}')
    payload = _b64(json.dumps({"sub": uid, "exp": int(time.time()) + 3600}, separators=(",", ":")).encode())
    signature = _b64(hmac.new(jwt_secret().encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def verify_token(token: str) -> str:
    try:
        header, payload, signature = token.split(".")
        expected = _b64(hmac.new(jwt_secret().encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise ValueError("signature")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if claims["exp"] <= int(time.time()) or not claims["sub"]:
            raise ValueError("expired")
        return claims["sub"]
    except Exception:
        raise HTTPException(401, "Invalid or expired bearer token", headers={"X-Code": "UNAUTHORIZED"})


class Reminder(Base):
    __tablename__ = "reminders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    type: Mapped[str] = mapped_column(String(10))                  # SALARY | BILL
    title: Mapped[str] = mapped_column(String(100))
    payee_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    notification_email: Mapped[Optional[str]] = mapped_column(String(254), nullable=True)
    amount_minor: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)  # paise/cents, never float
    currency: Mapped[str] = mapped_column(String(3), default="INR")
    day_of_month: Mapped[int] = mapped_column(Integer)
    remind_time: Mapped[str] = mapped_column(String(5))            # local HH:MM
    advance_days: Mapped[int] = mapped_column(Integer, default=0)
    timezone: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(10), default="ACTIVE")  # ACTIVE | PAUSED | DELETED
    next_fire_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    next_due_date: Mapped[Optional[dt.date]] = mapped_column(nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (Index("ix_fire", "next_fire_at", postgresql_where=text("status = 'ACTIVE'")),)


class ReminderEvent(Base):
    __tablename__ = "reminder_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reminder_id: Mapped[int] = mapped_column(ForeignKey("reminders.id"))
    due_date: Mapped[dt.date]
    status: Mapped[str] = mapped_column(String(10))                # QUEUED|SENT|PAID|FAILED
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    queued: Mapped[bool] = mapped_column(default=False)
    followup_due_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    followup_queued: Mapped[bool] = mapped_column(default=False)
    followup_sent_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    sent_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    paid_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    __table_args__ = (UniqueConstraint("reminder_id", "due_date"),)  # idempotency: one event per cycle


class IdemKey(Base):
    __tablename__ = "idempotency_keys"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64))
    key: Mapped[str] = mapped_column(String(100))
    reminder_id: Mapped[int] = mapped_column(Integer)
    __table_args__ = (UniqueConstraint("user_id", "key"),)


# ---------------- scheduling ----------------
def compute_next(day: int, hhmm: str, advance: int, tzname: str, after: dt.datetime):
    """First (fire_at_utc, due_date) strictly after `after`. Clamps day 29-31 to month end,
    computes in the user's local tz so DST is handled, then converts to UTC."""
    tz = ZoneInfo(tzname)
    h, m = map(int, hhmm.split(":"))
    local = after.replace(tzinfo=dt.timezone.utc).astimezone(tz)
    y, mo = local.year, local.month
    for _ in range(14):
        due = dt.date(y, mo, min(day, calendar.monthrange(y, mo)[1]))
        fire_local = dt.datetime.combine(due - dt.timedelta(days=advance), dt.time(h, m), tzinfo=tz)
        fire_utc = fire_local.astimezone(dt.timezone.utc).replace(tzinfo=None)
        if fire_utc > after:
            return fire_utc, due
        y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    raise RuntimeError("no next fire time")


NOTIFIER = configured_notifier()


def tick(db: Session, now: Optional[dt.datetime] = None, batch: int = 500) -> int:
    """Enqueue due reminder events. Sending is handled by the worker."""
    now = now or utcnow()
    oldest_due = db.scalar(select(func.min(Reminder.next_fire_at)).where(
        Reminder.status == "ACTIVE", Reminder.next_fire_at <= now))
    set_scheduler_lag((now - oldest_due).total_seconds() if oldest_due else 0)
    q = (select(Reminder)
         .where(Reminder.status == "ACTIVE", Reminder.next_fire_at <= now)
         .order_by(Reminder.next_fire_at).limit(batch).with_for_update(skip_locked=True))
    fired = 0
    changed_users = set()
    for r in db.scalars(q):
        already = db.scalar(select(ReminderEvent.id).where(
            ReminderEvent.reminder_id == r.id, ReminderEvent.due_date == r.next_due_date))
        if not already:
            ev = ReminderEvent(reminder_id=r.id, due_date=r.next_due_date, status="QUEUED", attempts=0)
            db.add(ev)
            fired += 1
        r.next_fire_at, r.next_due_date = compute_next(
            r.day_of_month, r.remind_time, r.advance_days, r.timezone, after=r.next_fire_at)
        changed_users.add(r.user_id)
    db.commit()
    for uid in changed_users:
        cache_delete_prefix(f"dashboard:{uid}:")
    publish_pending_events(db)
    # Cloud Run demo mode has no worker service. Without Redis, process the
    # durable DB-backed queue in this request so Cloud Scheduler can deliver.
    if not os.getenv("REDIS_URL"):
        worker_pass(db, now=now, limit=batch)
    return fired


MAX_DELIVERY_ATTEMPTS = 5


def publish_pending_events(db: Session, batch: int = 500, now: Optional[dt.datetime] = None) -> int:
    """Publish DB-backed events to Redis; queued flag is reset by worker on retry."""
    rows = list(db.scalars(select(ReminderEvent).where(
        ReminderEvent.status == "QUEUED", ReminderEvent.queued.is_(False),
        (ReminderEvent.next_attempt_at.is_(None) | (ReminderEvent.next_attempt_at <= (now or utcnow())))
    ).order_by(ReminderEvent.id).limit(batch)))
    q = get_queue()
    for ev in rows:
        q.enqueue(ev.id)
        ev.queued = True
    db.commit()
    return len(rows)


def process_event(db: Session, event_id: int, now: Optional[dt.datetime] = None) -> str:
    """Deliver one queued event with bounded exponential retries."""
    now = now or utcnow()
    ev = db.scalar(select(ReminderEvent).where(ReminderEvent.id == event_id).with_for_update())
    if not ev or ev.status != "QUEUED":
        return "ignored"
    r = db.get(Reminder, ev.reminder_id)
    if not r:
        ev.status = "FAILED"
        db.commit()
        get_queue().dead_letter(event_id)
        return "failed"
    ev.attempts += 1
    try:
        NOTIFIER.send(r, ev.due_date)
        ev.status, ev.sent_at, ev.queued = "SENT", now, False
        ev.followup_due_at = now + dt.timedelta(days=1)
        db.commit()
        increment("notifications_sent_total")
        return "sent"
    except Exception:
        increment("notifications_failed_total")
        ev.queued = False
        if ev.attempts >= MAX_DELIVERY_ATTEMPTS:
            ev.status = "FAILED"
            db.commit()
            get_queue().dead_letter(event_id)
            return "failed"
        ev.next_attempt_at = now + dt.timedelta(seconds=2 ** ev.attempts)
        db.commit()
        return "retry"


def worker_pass(db: Session, now: Optional[dt.datetime] = None, limit: int = 500) -> dict:
    """Consume ready queue entries and publish any expired retries."""
    now = now or utcnow()
    publish_pending_events(db, now=now)
    nudges = list(db.scalars(select(ReminderEvent).where(
        ReminderEvent.status == "SENT", ReminderEvent.followup_sent_at.is_(None),
        ReminderEvent.followup_queued.is_(False), ReminderEvent.followup_due_at <= now
    ).order_by(ReminderEvent.followup_due_at).limit(limit)))
    for ev in nudges:
        get_queue().enqueue(ev.id, kind="followup")
        ev.followup_queued = True
    db.commit()
    q = get_queue()
    results = {"sent": 0, "retry": 0, "failed": 0, "ignored": 0, "followup_sent": 0}
    for _ in range(limit):
        job = q.dequeue()
        if job is None:
            break
        kind, raw_id = job.split(":", 1) if isinstance(job, str) else ("delivery", str(job))
        event_id = int(raw_id)
        outcome = process_followup(db, event_id, now) if kind == "followup" else process_event(db, event_id, now)
        q.ack(job)
        results[outcome] += 1
    return results


def process_followup(db: Session, event_id: int, now: dt.datetime) -> str:
    ev = db.scalar(select(ReminderEvent).where(ReminderEvent.id == event_id).with_for_update())
    if not ev or ev.status != "SENT" or ev.followup_sent_at is not None:
        return "ignored"
    ev.followup_queued = False
    r = db.get(Reminder, ev.reminder_id)
    if not r:
        ev.followup_sent_at = now
        db.commit()
        return "ignored"
    NOTIFIER.send(r, ev.due_date)
    ev.followup_sent_at = now
    db.commit()
    increment("notifications_sent_total")
    return "followup_sent"


def worker_loop(interval: int = 2):
    while True:
        try:
            with SessionLocal() as db:
                worker_pass(db)
        except Exception as e:
            print("[worker] error:", e)
        time.sleep(interval)


def scheduler_loop(interval: int = 30):
    while True:
        try:
            with SessionLocal() as db:
                tick(db)
        except Exception as e:  # never let the loop die
            print("[scheduler] error:", e)
        time.sleep(interval)


# ---------------- schemas ----------------
HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


def _check_tz(v: str) -> str:
    try:
        ZoneInfo(v)
    except Exception:
        raise ValueError("must be a valid IANA timezone, e.g. Asia/Kolkata")
    return v


class ReminderIn(BaseModel):
    type: Literal["SALARY", "BILL"]
    title: str = Field(min_length=1, max_length=100)
    payee_name: Optional[str] = Field(None, max_length=100)
    notification_email: Optional[str] = Field(None, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    amount_minor: Optional[int] = Field(None, gt=0, le=10**12)
    currency: str = Field("INR", pattern=r"^[A-Z]{3}$")
    day_of_month: int = Field(ge=1, le=31)
    remind_time: str = Field("09:00", pattern=HHMM)
    advance_days: int = Field(0, ge=0, le=15)
    timezone: str = "Asia/Kolkata"
    _tz = field_validator("timezone")(_check_tz)


class ReminderPatch(BaseModel):
    version: int                                  # optimistic locking
    title: Optional[str] = Field(None, min_length=1, max_length=100)
    payee_name: Optional[str] = Field(None, max_length=100)
    notification_email: Optional[str] = Field(None, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    amount_minor: Optional[int] = Field(None, gt=0, le=10**12)
    day_of_month: Optional[int] = Field(None, ge=1, le=31)
    remind_time: Optional[str] = Field(None, pattern=HHMM)
    advance_days: Optional[int] = Field(None, ge=0, le=15)
    timezone: Optional[str] = None

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v):
        return v if v is None else _check_tz(v)


def out(r: Reminder) -> dict:
    return {c.name: getattr(r, c.name) for c in Reminder.__table__.columns if c.name != "user_id"}


# ---------------- app ----------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    if os.getenv("AUTO_CREATE_SCHEMA") == "1":
        Base.metadata.create_all(engine)
    if os.getenv("SCHEDULER_ENABLED") == "1":
        threading.Thread(target=scheduler_loop, daemon=True).start()
    if os.getenv("WORKER_ENABLED") == "1":
        threading.Thread(target=worker_loop, daemon=True).start()
    yield


app = FastAPI(
    title="Monthly Payment Reminder Demo",
    description=("Monthly reminders for staff salaries and household bills.\n"
                 "Sign up or log in, then use Swagger Authorize with the returned JWT bearer token; X-User-Id is not trusted."),
    lifespan=lifespan,
)
app.add_middleware(RequestIdMiddleware)
bearer = HTTPBearer(auto_error=False)


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


def err(status, code, message, fields=None):
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message, "fields": fields or {}}})


@app.exception_handler(HTTPException)
async def http_err(_: Request, e: HTTPException):
    code = (e.headers or {}).get("X-Code", "ERROR")
    return err(e.status_code, code, str(e.detail))


@app.exception_handler(RequestValidationError)
async def validation_err(_: Request, e: RequestValidationError):
    fields = {".".join(str(p) for p in x["loc"][1:]): x["msg"] for x in e.errors()}
    return err(422, "VALIDATION_ERROR", "Invalid request", fields)


def get_db():
    with SessionLocal() as db:
        yield db


def user_id(credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> str:
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(401, "Bearer token required", headers={"X-Code": "UNAUTHORIZED"})
    uid = verify_token(credentials.credentials)
    if not consume_user_token(uid):
        raise HTTPException(429, "Rate limit exceeded", headers={"X-Code": "RATE_LIMITED"})
    return uid


def require_admin_token(x_admin_token: Optional[str] = Header(None)) -> None:
    configured = os.getenv("ADMIN_TOKEN")
    if not configured:
        raise HTTPException(503, "Admin endpoint is not configured", headers={"X-Code": "ADMIN_NOT_CONFIGURED"})
    if not x_admin_token or not hmac.compare_digest(x_admin_token, configured):
        raise HTTPException(401, "Invalid admin token", headers={"X-Code": "UNAUTHORIZED"})


class AuthInput(BaseModel):
    user_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.@-]+$")
    password: str = Field(min_length=8, max_length=128)


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return _b64(salt) + "." + _b64(digest)


def check_password(password: str, encoded: str) -> bool:
    salt_text, digest = encoded.split(".", 1)
    salt = base64.urlsafe_b64decode(salt_text + "=" * (-len(salt_text) % 4))
    return hmac.compare_digest(hash_password(password, salt).split(".", 1)[1], digest)


def max_users() -> int:
    try:
        return max(1, int(os.getenv("MAX_USERS", "200")))
    except ValueError:
        return 200


@app.post("/v1/auth/signup", status_code=201)
def signup(body: AuthInput, db: Session = Depends(get_db)):
    jwt_secret()
    if db.get(UserAccount, body.user_id):
        raise HTTPException(409, "User already exists", headers={"X-Code": "USER_EXISTS"})
    if db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(81423017)"))
    if db.scalar(select(func.count()).select_from(UserAccount)) >= max_users():
        raise HTTPException(409, f"Demo user limit of {max_users()} reached", headers={"X-Code": "USER_LIMIT_REACHED"})
    db.add(UserAccount(user_id=body.user_id, password_hash=hash_password(body.password)))
    db.commit()
    return {"access_token": issue_token(body.user_id), "token_type": "bearer"}


@app.post("/v1/auth/login")
def login(body: AuthInput, db: Session = Depends(get_db)):
    jwt_secret()
    user = db.get(UserAccount, body.user_id)
    if not user or not check_password(body.password, user.password_hash):
        raise HTTPException(401, "Invalid credentials", headers={"X-Code": "UNAUTHORIZED"})
    return {"access_token": issue_token(body.user_id), "token_type": "bearer"}


def owned(db: Session, uid: str, rid: int) -> Reminder:
    r = db.get(Reminder, rid)
    if not r or r.user_id != uid or r.status == "DELETED":
        raise HTTPException(404, "Reminder not found", headers={"X-Code": "NOT_FOUND"})  # 404 also hides others' ids
    return r


def require_demo_mode() -> None:
    if os.getenv("DEMO_MODE") != "1":
        raise HTTPException(404, "Not found", headers={"X-Code": "NOT_FOUND"})


@app.post("/v1/reminders", status_code=201)
def create(body: ReminderIn, uid: str = Depends(user_id), db: Session = Depends(get_db),
           idempotency_key: Optional[str] = Header(None)):
    if idempotency_key:
        prev = db.scalar(select(IdemKey).where(IdemKey.user_id == uid, IdemKey.key == idempotency_key))
        if prev:
            return out(db.get(Reminder, prev.reminder_id))
    count = db.scalar(select(func.count()).select_from(Reminder).where(
        Reminder.user_id == uid, Reminder.status != "DELETED"))
    if count >= MAX_REMINDERS_PER_USER:
        raise HTTPException(409, f"Limit of {MAX_REMINDERS_PER_USER} reminders reached", headers={"X-Code": "LIMIT_REACHED"})
    r = Reminder(user_id=uid, **body.model_dump())
    r.next_fire_at, r.next_due_date = compute_next(r.day_of_month, r.remind_time, r.advance_days, r.timezone, utcnow())
    db.add(r)
    db.flush()
    if idempotency_key:
        db.add(IdemKey(user_id=uid, key=idempotency_key, reminder_id=r.id))
    db.commit()
    cache_delete_prefix(f"dashboard:{uid}:")
    return out(r)


@app.post("/v1/reminders/{rid}/test-fire")
def test_fire(rid: int, _: None = Depends(require_demo_mode), uid: str = Depends(user_id),
              db: Session = Depends(get_db)):
    reminder = db.scalar(select(Reminder).where(Reminder.id == rid).with_for_update())
    if not reminder or reminder.user_id != uid or reminder.status == "DELETED":
        raise HTTPException(404, "Reminder not found", headers={"X-Code": "NOT_FOUND"})
    if not consume_user_token(uid, capacity=10, refill_per_second=1 / 60, namespace="test-fire"):
        raise HTTPException(429, "Demo test-fire limit is 10 per minute", headers={"X-Code": "RATE_LIMITED"})
    event = db.scalar(select(ReminderEvent).where(
        ReminderEvent.reminder_id == rid, ReminderEvent.due_date == reminder.next_due_date))
    if event and event.status == "SENT":
        return {"id": event.id, "reminder_id": rid, "due_date": event.due_date, "status": event.status}
    if event is None:
        event = ReminderEvent(reminder_id=rid, due_date=reminder.next_due_date, status="QUEUED", attempts=0)
        db.add(event)
        db.flush()
    ConsoleNotifier().send(reminder, event.due_date)
    event.status, event.attempts, event.sent_at = "SENT", event.attempts + 1, utcnow()
    event.followup_due_at = event.sent_at + dt.timedelta(days=1)
    db.commit()
    increment("notifications_sent_total")
    return {"id": event.id, "reminder_id": rid, "due_date": event.due_date, "status": event.status}


@app.post("/v1/demo/seed")
def seed_demo(_: None = Depends(require_demo_mode), uid: str = Depends(user_id), db: Session = Depends(get_db)):
    samples = [
        {"type": "SALARY", "title": "Cook salary", "payee_name": "Raju", "amount_minor": 1200000, "day_of_month": 5},
        {"type": "SALARY", "title": "Cleaner salary", "payee_name": "Meena", "amount_minor": 800000, "day_of_month": 7},
        {"type": "SALARY", "title": "Driver salary", "payee_name": "Suresh", "amount_minor": 1500000, "day_of_month": 10},
        {"type": "SALARY", "title": "Dog-walker salary", "payee_name": "Anil", "amount_minor": 500000, "day_of_month": 12},
        {"type": "BILL", "title": "Rent", "amount_minor": 2500000, "day_of_month": 1, "advance_days": 2},
        {"type": "BILL", "title": "Electricity", "amount_minor": 350000, "day_of_month": 15, "advance_days": 3},
    ]
    db.scalar(select(UserAccount).where(UserAccount.user_id == uid).with_for_update())
    existing = {(r.type, r.title): r for r in db.scalars(select(Reminder).where(
        Reminder.user_id == uid, Reminder.status != "DELETED"))}
    missing = [sample for sample in samples if (sample["type"], sample["title"]) not in existing]
    if len(existing) + len(missing) > MAX_REMINDERS_PER_USER:
        raise HTTPException(409, f"Limit of {MAX_REMINDERS_PER_USER} reminders reached", headers={"X-Code": "LIMIT_REACHED"})
    for sample in missing:
        body = ReminderIn(**sample)
        reminder = Reminder(user_id=uid, **body.model_dump())
        reminder.next_fire_at, reminder.next_due_date = compute_next(
            reminder.day_of_month, reminder.remind_time, reminder.advance_days, reminder.timezone, utcnow())
        db.add(reminder)
        existing[(reminder.type, reminder.title)] = reminder
    db.commit()
    cache_delete_prefix(f"dashboard:{uid}:")
    return {"items": [out(existing[(s["type"], s["title"])]) for s in samples]}


@app.get("/v1/reminders")
def list_(uid: str = Depends(user_id), db: Session = Depends(get_db),
          type: Optional[Literal["SALARY", "BILL"]] = None,
          status: Optional[Literal["ACTIVE", "PAUSED"]] = None,
          cursor: int = 0, limit: int = Query(20, ge=1, le=100)):
    q = select(Reminder).where(Reminder.user_id == uid, Reminder.status != "DELETED", Reminder.id > cursor)
    if type:
        q = q.where(Reminder.type == type)
    if status:
        q = q.where(Reminder.status == status)
    rows = list(db.scalars(q.order_by(Reminder.id).limit(limit + 1)))
    more = len(rows) > limit
    rows = rows[:limit]
    return {"items": [out(r) for r in rows], "next_cursor": rows[-1].id if more else None}


@app.get("/v1/reminders/{rid}")
def get_one(rid: int, uid: str = Depends(user_id), db: Session = Depends(get_db)):
    r = owned(db, uid, rid)
    evs = db.scalars(select(ReminderEvent).where(ReminderEvent.reminder_id == rid)
                     .order_by(ReminderEvent.due_date.desc()).limit(6))
    return {**out(r), "recent_events": [{"due_date": e.due_date, "status": e.status} for e in evs]}


@app.get("/v1/reminders/{rid}/events")
def list_events(rid: int, uid: str = Depends(user_id), db: Session = Depends(get_db)):
    owned(db, uid, rid)
    rows = db.scalars(select(ReminderEvent).where(ReminderEvent.reminder_id == rid)
                      .order_by(ReminderEvent.due_date.desc()))
    return {"items": [{"id": e.id, "due_date": e.due_date, "status": e.status,
                       "attempts": e.attempts, "sent_at": e.sent_at, "paid_at": e.paid_at} for e in rows]}


@app.patch("/v1/reminders/{rid}")
def update(rid: int, body: ReminderPatch, uid: str = Depends(user_id), db: Session = Depends(get_db)):
    r = owned(db, uid, rid)
    if body.version != r.version:
        raise HTTPException(409, "Version conflict, reload and retry", headers={"X-Code": "VERSION_CONFLICT"})
    changes = body.model_dump(exclude_unset=True, exclude={"version"})
    for k, v in changes.items():
        if v is not None:
            setattr(r, k, v)
    if {"day_of_month", "remind_time", "advance_days", "timezone"} & changes.keys() and r.status == "ACTIVE":
        r.next_fire_at, r.next_due_date = compute_next(r.day_of_month, r.remind_time, r.advance_days, r.timezone, utcnow())
    r.version += 1
    db.commit()
    cache_delete_prefix(f"dashboard:{uid}:")
    return out(r)


@app.delete("/v1/reminders/{rid}", status_code=204)
def delete(rid: int, uid: str = Depends(user_id), db: Session = Depends(get_db)):
    r = owned(db, uid, rid)
    r.status, r.next_fire_at = "DELETED", None   # soft delete keeps history
    r.version += 1
    db.commit()
    cache_delete_prefix(f"dashboard:{uid}:")


@app.post("/v1/reminders/{rid}/pause")
def pause(rid: int, uid: str = Depends(user_id), db: Session = Depends(get_db)):
    r = owned(db, uid, rid)
    r.status, r.next_fire_at = "PAUSED", None
    r.version += 1
    db.commit()
    cache_delete_prefix(f"dashboard:{uid}:")
    return out(r)


@app.post("/v1/reminders/{rid}/resume")
def resume(rid: int, uid: str = Depends(user_id), db: Session = Depends(get_db)):
    r = owned(db, uid, rid)
    r.status = "ACTIVE"
    r.next_fire_at, r.next_due_date = compute_next(r.day_of_month, r.remind_time, r.advance_days, r.timezone, utcnow())
    r.version += 1
    db.commit()
    cache_delete_prefix(f"dashboard:{uid}:")
    return out(r)


@app.post("/v1/reminders/{rid}/mark-paid")
def mark_paid(rid: int, uid: str = Depends(user_id), db: Session = Depends(get_db)):
    r = owned(db, uid, rid)
    ev = db.scalar(select(ReminderEvent).where(ReminderEvent.reminder_id == rid)
                   .order_by(ReminderEvent.due_date.desc()).limit(1))
    if not ev:
        raise HTTPException(409, "Nothing to mark paid yet", headers={"X-Code": "NO_OPEN_EVENT"})
    ev.status, ev.paid_at = "PAID", utcnow()
    db.commit()
    cache_delete_prefix(f"dashboard:{uid}:")
    return {"reminder_id": rid, "due_date": ev.due_date, "status": ev.status}


@app.get("/v1/dashboard/upcoming")
def upcoming(days: int = Query(30, ge=1, le=366), uid: str = Depends(user_id), db: Session = Depends(get_db)):
    cache_key = f"dashboard:{uid}:{days}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    horizon = dt.date.today() + dt.timedelta(days=days)
    rows = list(db.scalars(select(Reminder).where(
        Reminder.user_id == uid, Reminder.status == "ACTIVE", Reminder.next_due_date <= horizon)
        .order_by(Reminder.next_due_date)))
    result = {"items": [{"id": r.id, "title": r.title, "due_date": r.next_due_date, "amount_minor": r.amount_minor} for r in rows],
              "total_minor": sum(r.amount_minor or 0 for r in rows)}
    cache_set(cache_key, result, ttl=30)
    return result


@app.post("/admin/tick")
def admin_tick(_: None = Depends(require_admin_token), db: Session = Depends(get_db)):
    return {"fired": tick(db)}


@app.post("/admin/work")
def admin_work(_: None = Depends(require_admin_token), db: Session = Depends(get_db)):
    return worker_pass(db)


@app.get("/healthz")
def health(db: Session = Depends(get_db)):
    db.execute(text("select 1"))
    return {"ok": True}


@app.get("/metrics", include_in_schema=False)
def metrics():
    return PlainTextResponse(render_metrics(get_queue().depth()), media_type="text/plain; version=0.0.4; charset=utf-8")
