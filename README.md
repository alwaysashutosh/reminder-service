# Monthly Payment Reminder Service

FastAPI service for monthly staff-salary and bill reminders. Money is stored as integer minor units (paise/cents). See [docs/architecture.md](docs/architecture.md) for the component and scheduling diagrams.

## Run with Docker Compose

```sh
docker compose up --build
```

Compose starts PostgreSQL, Redis, the Alembic migration job, the API, a worker, and MailHog. Set `POSTGRES_PASSWORD`, `DATABASE_URL`, `JWT_SECRET`, and `ADMIN_TOKEN` in your shell before starting Compose; compose files have no credential defaults. `SCHEDULER_ENABLED` defaults to `0`; set it to `1` only for local in-process polling. In production Cloud Scheduler calls the protected tick endpoint. API docs are at `http://localhost:8000/docs`; MailHog is at `http://localhost:8025`.

PowerShell setup for local Compose (generates credentials in the current shell and does not write them into the repo):

```powershell
$env:POSTGRES_PASSWORD = (python -c "import secrets; print(secrets.token_hex(24))")
$env:DATABASE_URL = "postgresql+psycopg://reminders:$($env:POSTGRES_PASSWORD)@db/reminders"
$env:JWT_SECRET = (python -c "import secrets; print(secrets.token_hex(32))")
$env:ADMIN_TOKEN = (python -c "import secrets; print(secrets.token_hex(32))")
docker compose up --build
```

Create an account and use its bearer token for reminder APIs:

```sh
TOKEN=$(curl -s localhost:8000/v1/auth/signup \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"demo","password":"correct-horse-battery"}' | jq -r .access_token)

curl -X POST localhost:8000/v1/reminders \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"type":"BILL","title":"Rent","amount_minor":2500000,"day_of_month":1,"advance_days":2,"timezone":"Asia/Kolkata"}'
```

Email channel reminders need `notification_email`; absent or failed SMTP delivery falls back to console. Set `NOTIFICATION_CHANNEL=console`, `email`, or `push`. Push is intentionally a stub. `POST /admin/tick` and `POST /admin/work` are unauthenticated demo/testing helpers and must be protected or removed before deployment.

## Run locally

Install dependencies, configure a database URL, run migrations, and start the API:

```powershell
python -m pip install -r requirements.txt
$env:DATABASE_URL = 'sqlite:///./reminders.db' # PowerShell; use export DATABASE_URL=... in bash
$env:JWT_SECRET = (python -c "import secrets; print(secrets.token_hex(32))")
$env:ADMIN_TOKEN = (python -c "import secrets; print(secrets.token_hex(32))")
alembic upgrade head
uvicorn app.main:app --reload
```

Run checks with `PYTHONPATH=.` set if your pytest launcher does not add the repository root to Python's import path:

```sh
ruff check app tests migrations
pytest -q
```

Run the suite against a real Postgres service with Compose (includes the concurrent scheduler/worker test):

```sh
docker compose --profile test run --rm tests
```

## API and safeguards

- `POST /v1/auth/signup`, `POST /v1/auth/login`: development password signup/login returning one-hour HMAC JWTs.
- `POST/GET /v1/reminders`, `GET/PATCH/DELETE /v1/reminders/{id}`: scoped CRUD; patch requires a version and uses optimistic locking; delete is soft.
- `POST /v1/reminders/{id}/pause`, `/resume`, `/mark-paid`: lifecycle and payment tracking.
- `GET /v1/dashboard/upcoming?days=30`: upcoming totals, cached in Redis for 30 seconds and invalidated by writes.
- `GET /healthz`, `GET /metrics`, `GET /docs`; `POST /admin/tick`, `POST /admin/work` require `X-Admin-Token`.
- Validation covers reminder kind, positive integer minor amount, currency, month day, 24-hour local time, advance window, IANA timezone, and email shape. Errors use `{ "error": { "code", "message", "fields" } }`.
- Duplicate create requests can use `Idempotency-Key`. Reminder ownership always comes from JWT `sub`; missing, invalid, or expired tokens are rejected.
- A per-user Redis token bucket starts at 60 requests and refills at one token per second. Local runs use an in-memory fallback.

## Scheduling and scale design

The scheduler polls batches of at most 500 active rows ordered by `next_fire_at`. Postgres row locks with `SKIP LOCKED` let scheduler replicas divide due rows. It inserts one unique event per reminder and due date, advances the next monthly fire time in the reminder's timezone, and publishes the event ID to Redis. The worker locks the event row, sends via the configured notifier, and records the result. Failed sends retry after exponential delays and enter the dead-letter list after five attempts. Redis AOF and a two-minute claim lease help recover work if a worker exits while holding a job. One unpaid event gets a single follow-up after 24 hours.

For a million users, keep API, scheduler, and worker replicas separate; partition traffic by user, use cursor pagination, size PostgreSQL connections per process, monitor queue age/depth, and tune worker concurrency against the notification provider's quota. The included Compose setup is a development topology, not a million-user capacity claim.

## Built and deliberately out of scope

Built: SQLAlchemy models, initial Alembic migration, Postgres partial active-fire index, Redis queue/cache/rate limiter, JWT signup/login, Console/SMTP/Push-stub notifiers, retries and DLQ, one-day nudge, request IDs and JSON logs, Prometheus text metrics at `/metrics`, API tests, and GitHub Actions lint/test/container-build workflow. See [DEPLOY.md](DEPLOY.md) for a Cloud Run/Cloud SQL/Memorystore/Cloud Scheduler runbook. Its commands have not been executed.

Not included: real email verification, password recovery or JWT refresh/rotation, managed identity provider, provider-grade push delivery, Kubernetes/Helm and HPA, Grafana deployment, measured load-test results, a completed Postgres concurrency run, or the optional Anthropic parsing endpoint. The admin endpoints use a shared token; restrict access to the Scheduler job configuration and rotate that token. Do not describe the current setup as load-tested or production-hardened.
