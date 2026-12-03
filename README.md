# Monthly Payment Reminder

FastAPI service for monthly salary reminders (cook, cleaner, driver, dog-walker) and household bills (rent, electricity). Amounts are integer minor units. The Cloud Run evaluation setup is intentionally limited to Cloud Run, Cloud SQL Postgres, and Cloud Scheduler, with credentials in Secret Manager.

## Live demo

This repository now contains the Cloud Run deployment scripts; no public demo URL has been deployed from this workspace yet. The implemented demo features are JWT signup/login, owner-scoped reminder CRUD, the six sample reminders, test-fire events, a protected admin tick, automatic Alembic migrations, and console notifications. The Cloud Scheduler to Cloud Run flow is configured by `deploy.sh` but has not been run or verified against Google Cloud.

Once deployed, open the `/docs` URL. Sign up or log in, then use Swagger **Authorize** with the returned bearer JWT. Try:

- `POST /v1/demo/seed` to create Cook, Cleaner, Driver, Dog-walker, Rent, and Electricity reminders (safe to repeat).
- `POST /v1/reminders/{id}/test-fire` to immediately create and send one event for your reminder.
- `GET /v1/reminders/{id}/events` to see the `SENT` event.
- `POST /admin/tick` is reserved for Cloud Scheduler and requires `X-Admin-Token`.

The evaluation service defaults to a cap of 200 users and 50 reminders per user. Notifications go to the container console; SMTP and push are not wired into this Cloud Run demo. With min instances set to zero, the first request after idle can have a cold start of a few seconds.

## Run locally

For the full local development stack (Postgres, optional Redis queue/cache, MailHog, API, and worker), set local-only credentials and start Compose:

```powershell
$env:POSTGRES_PASSWORD = (python -c "import secrets; print(secrets.token_hex(24))")
$env:DATABASE_URL = "postgresql+psycopg://reminders:$($env:POSTGRES_PASSWORD)@db/reminders"
$env:JWT_SECRET = (python -c "import secrets; print(secrets.token_hex(32))")
$env:ADMIN_TOKEN = (python -c "import secrets; print(secrets.token_hex(32))")
docker compose up --build
```

Redis is optional in the application. Without `REDIS_URL`, rate limiting uses process memory and dashboard caching is skipped; scheduler tick processes the queue inline, so the Cloud Run topology needs no separate worker. Compose enables Redis to exercise the queued worker path. API docs are at `http://localhost:8000/docs`; MailHog is at `http://localhost:8025`.

Run the default local tests with:

```sh
PYTHONPATH=. pytest -q
```

The real-Postgres profile migrates a fresh database before running tests, including the concurrent scheduler test and the `10^12` amount test:

```sh
docker compose --profile test run --build --rm test-migrate
docker compose --profile test run --build --rm tests
```

## API and scheduling

- `POST /v1/auth/signup`, `POST /v1/auth/login`: one-hour HMAC JWTs; protected data APIs derive `user_id` from the token.
- `POST/GET /v1/reminders`, `GET/PATCH/DELETE /v1/reminders/{id}`: owner-scoped CRUD, optimistic version checks, soft delete, and idempotent create support.
- `POST /v1/reminders/{id}/pause`, `/resume`, `/mark-paid`; `GET /v1/reminders/{id}/events`.
- `GET /v1/dashboard/upcoming`; `GET /healthz`; `GET /metrics`.
- `POST /v1/demo/seed` and `/v1/reminders/{id}/test-fire` exist only when `DEMO_MODE=1`.
- `POST /admin/tick` and `/admin/work` require a configured `X-Admin-Token`; absent configuration fails closed.

The scheduler locks active due reminders with Postgres `FOR UPDATE SKIP LOCKED`, creates one event per reminder cycle, and advances the next monthly fire date in the reminder timezone. With Redis configured, it publishes to Redis and a worker sends; with Redis absent, `/admin/tick` sends inline. Delivery has bounded exponential retries and a dead-letter state. One unpaid event receives a follow-up after 24 hours. Startup migrations use a Postgres transaction advisory lock.

## Cloud deployment

See [DEPLOY.md](DEPLOY.md) for prerequisites, `./deploy.sh`, the evaluator flow, and `./teardown.sh`. Deployment, Cloud SQL/Postgres integration, Cloud Scheduler invocation, Cloud Run cold-start timing, and the cloud smoke test remain unverified until an explicit deployment is authorized and run.
