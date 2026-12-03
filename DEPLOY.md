# Google Cloud deployment runbook

Manual instructions only; no `gcloud` command has been run. Default region is `asia-south1`. Cloud SQL `db-f1-micro` is the smallest shared-core evaluation tier and is not covered by the Cloud SQL SLA. Do not treat it as a production sizing recommendation. The service also requires Redis for queue/cache/rate limiting, so deployment provisions Memorystore and private VPC egress. [Cloud SQL machine types](https://docs.cloud.google.com/sql/docs/postgres/machine-series-overview), [Memorystore tiers](https://docs.cloud.google.com/memorystore/docs/redis/redis-tiers), [Cloud Run Direct VPC egress](https://docs.cloud.google.com/run/docs/configuring/vpc-direct-vpc)

Wait for explicit approval before running these commands. Confirm PROJECT_ID, region, and that a billing budget alert is set first. Budgets notify; they do not cap spend. [Budget alerts](https://docs.cloud.google.com/billing/docs/how-to/budgets)

## Variables and budget alert

```sh
export PROJECT_ID="YOUR_PROJECT_ID"
export REGION="asia-south1"
export INSTANCE="reminder-pg"
export REDIS_INSTANCE="reminder-redis"
export DB_NAME="reminders"
export DB_USER="reminder_app"
export SERVICE="monthly-reminder-api"
export WORKER_SERVICE="monthly-reminder-worker"
export SCHEDULER_JOB="monthly-reminder-tick"
export RUNTIME_SA="reminder-runtime"
export SCHEDULER_SA="reminder-scheduler"
export BILLING_ACCOUNT_ID="YOUR_BILLING_ACCOUNT_ID"
gcloud config set project "$PROJECT_ID"
gcloud billing budgets create --billing-account="$BILLING_ACCOUNT_ID" \
  --display-name="monthly-reminder-budget" --budget-amount=50USD \
  --threshold-rule=percent=0.50 --threshold-rule=percent=0.90 --threshold-rule=percent=1.00
```

## 1. Enable APIs

```sh
gcloud services enable run.googleapis.com sqladmin.googleapis.com cloudscheduler.googleapis.com \
  secretmanager.googleapis.com redis.googleapis.com compute.googleapis.com \
  cloudbuild.googleapis.com artifactregistry.googleapis.com
```

## 2. Create Cloud SQL and Memorystore

```sh
gcloud sql instances create "$INSTANCE" --database-version=POSTGRES_16 \
  --tier=db-f1-micro --edition=ENTERPRISE --region="$REGION"
gcloud sql databases create "$DB_NAME" --instance="$INSTANCE"
read -rsp "New database password: " DB_PASSWORD; printf '\n'
gcloud sql users create "$DB_USER" --instance="$INSTANCE" --password="$DB_PASSWORD"
INSTANCE_CONNECTION_NAME="$(gcloud sql instances describe "$INSTANCE" --format='value(connectionName)')"
gcloud redis instances create "$REDIS_INSTANCE" --size=1 --tier=basic \
  --region="$REGION" --network=default
REDIS_HOST="$(gcloud redis instances describe "$REDIS_INSTANCE" --region="$REGION" --format='value(host)')"
```

Confirm that the project has a default VPC/subnet in this region. Memorystore Basic is a single-node option. [Cloud SQL creation](https://docs.cloud.google.com/sql/docs/postgres/create-instance), [Memorystore creation](https://docs.cloud.google.com/memorystore/docs/redis/create-manage-instances)

## 3. Store values in Secret Manager

Create the secrets below after generating URL-safe database credentials. Cloud Run receives `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`, and `ADMIN_TOKEN` through Secret Manager `--set-secrets`; don't set these as plain env vars. [Cloud Run secrets](https://docs.cloud.google.com/run/docs/configuring/services/secrets), [Secret Manager versions](https://docs.cloud.google.com/secret-manager/docs/add-secret-version)

```sh
DATABASE_URL="postgresql+psycopg://${DB_USER}:${DB_PASSWORD}@/${DB_NAME}?host=/cloudsql/${INSTANCE_CONNECTION_NAME}"
REDIS_URL="redis://${REDIS_HOST}:6379/0"
JWT_SECRET="$(openssl rand -hex 32)"
ADMIN_TOKEN="$(openssl rand -hex 32)"
gcloud secrets create reminder-database-url --replication-policy=automatic
gcloud secrets create reminder-redis-url --replication-policy=automatic
gcloud secrets create reminder-jwt-secret --replication-policy=automatic
gcloud secrets create reminder-admin-token --replication-policy=automatic
printf '%s' "$DATABASE_URL" | gcloud secrets versions add reminder-database-url --data-file=-
printf '%s' "$REDIS_URL" | gcloud secrets versions add reminder-redis-url --data-file=-
printf '%s' "$JWT_SECRET" | gcloud secrets versions add reminder-jwt-secret --data-file=-
printf '%s' "$ADMIN_TOKEN" | gcloud secrets versions add reminder-admin-token --data-file=-
gcloud iam service-accounts create "$RUNTIME_SA"
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${RUNTIME_SA}@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role=roles/cloudsql.client
gcloud iam service-accounts create "$SCHEDULER_SA"
```

Grant the runtime service account `roles/secretmanager.secretAccessor` on each of the four secrets using `gcloud secrets add-iam-policy-binding`. The Secret Manager values are piped, not printed. [Secret access](https://docs.cloud.google.com/secret-manager/docs/access-control)

## 4. Deploy API and worker to Cloud Run

Cloud Run supplies `PORT`. The API is public for signup/login; API data routes require JWT. Deploy a second service with the worker loop enabled and one minimum instance so it can continually drain Redis; that setting has ongoing cost. Both services need Cloud SQL attachment and Direct VPC egress for Memorystore. [Deploy from source](https://docs.cloud.google.com/run/docs/deploying-source-code), [Cloud SQL from Cloud Run](https://docs.cloud.google.com/sql/docs/postgres/connect-instance-cloud-run)

```sh
gcloud run deploy "$SERVICE" --source . --region="$REGION" --allow-unauthenticated \
  --add-cloudsql-instances="$INSTANCE_CONNECTION_NAME" --network=default --subnet=default \
  --vpc-egress=private-ranges-only \
  --service-account="${RUNTIME_SA}@${PROJECT_ID}.iam.gserviceaccount.com" \
  --set-secrets="DATABASE_URL=reminder-database-url:latest,REDIS_URL=reminder-redis-url:latest,JWT_SECRET=reminder-jwt-secret:latest,ADMIN_TOKEN=reminder-admin-token:latest" \
  --set-env-vars="SCHEDULER_ENABLED=0,WORKER_ENABLED=0,NOTIFICATION_CHANNEL=console"
gcloud run deploy "$WORKER_SERVICE" --source . --region="$REGION" --no-allow-unauthenticated \
  --min=1 --no-cpu-throttling --add-cloudsql-instances="$INSTANCE_CONNECTION_NAME" \
  --network=default --subnet=default --vpc-egress=private-ranges-only \
  --service-account="${RUNTIME_SA}@${PROJECT_ID}.iam.gserviceaccount.com" \
  --set-secrets="DATABASE_URL=reminder-database-url:latest,REDIS_URL=reminder-redis-url:latest,JWT_SECRET=reminder-jwt-secret:latest,ADMIN_TOKEN=reminder-admin-token:latest" \
  --set-env-vars="SCHEDULER_ENABLED=0,WORKER_ENABLED=1,NOTIFICATION_CHANNEL=console"
```

Run Alembic once against the Cloud SQL database before relying on the service. Use a one-off Cloud Run Job or Cloud Build job with the same image and `DATABASE_URL` secret. Do not rely on `create_all` at startup.

## 5. Create Cloud Scheduler

The job sends the admin token as a custom header. Cloud Scheduler stores custom headers in its job configuration; restrict job inspection/update access. [Scheduler HTTP authentication](https://docs.cloud.google.com/scheduler/docs/http-target-auth), [create HTTP job flags](https://docs.cloud.google.com/sdk/gcloud/reference/scheduler/jobs/create/http)

```sh
SERVICE_URL="$(gcloud run services describe "$SERVICE" --region="$REGION" --format='value(status.url)')"
gcloud scheduler jobs create http "$SCHEDULER_JOB" --location="$REGION" \
  --schedule="* * * * *" --time-zone="Etc/UTC" --uri="${SERVICE_URL}/admin/tick" \
  --http-method=POST --headers="X-Admin-Token=${ADMIN_TOKEN}" --attempt-deadline=60s
```

## 6. Smoke test

Use a test account and don't print the access token in shared logs.

```sh
curl -fsS "$SERVICE_URL/healthz"
TOKEN="$(curl -fsS -X POST "$SERVICE_URL/v1/auth/signup" -H 'Content-Type: application/json' \
  -d '{"user_id":"smoke-user","password":"REPLACE_WITH_LOCAL_TEST_PASSWORD"}' | jq -r .access_token)"
curl -fsS -X POST "$SERVICE_URL/v1/reminders" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"type":"BILL","title":"Smoke test","day_of_month":1,"timezone":"Asia/Kolkata"}'
curl -fsS -X POST "$SERVICE_URL/admin/tick" -H "X-Admin-Token: ${ADMIN_TOKEN}"
```

## TEARDOWN

These commands delete the service data and resources. Confirm the database is no longer needed before running them.

```sh
gcloud scheduler jobs delete "$SCHEDULER_JOB" --location="$REGION" --quiet
gcloud run services delete "$WORKER_SERVICE" --region="$REGION" --quiet
gcloud run services delete "$SERVICE" --region="$REGION" --quiet
gcloud redis instances delete "$REDIS_INSTANCE" --region="$REGION" --quiet
gcloud sql instances delete "$INSTANCE" --quiet
gcloud secrets delete reminder-database-url --quiet
gcloud secrets delete reminder-redis-url --quiet
gcloud secrets delete reminder-jwt-secret --quiet
gcloud secrets delete reminder-admin-token --quiet
gcloud iam service-accounts delete "${SCHEDULER_SA}@${PROJECT_ID}.iam.gserviceaccount.com" --quiet
gcloud iam service-accounts delete "${RUNTIME_SA}@${PROJECT_ID}.iam.gserviceaccount.com" --quiet
```

Cloud SQL and Memorystore keep billing until deleted. A budget alert does not stop charges.
