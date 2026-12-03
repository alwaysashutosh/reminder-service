#!/bin/sh
set -eu

PROJECT_ID=${PROJECT_ID:-}
REGION=${REGION:-asia-south1}
if [ -z "$PROJECT_ID" ]; then
    printf 'Google Cloud PROJECT_ID: '
    read -r PROJECT_ID
fi
INSTANCE=${INSTANCE:-reminder-pg}
DB_NAME=${DB_NAME:-reminders}
DB_USER=${DB_USER:-reminder_app}
SERVICE=${SERVICE:-monthly-reminder-demo}
SCHEDULER_JOB=${SCHEDULER_JOB:-monthly-reminder-tick}
RUNTIME_SA=${RUNTIME_SA:-reminder-runtime}
SECRET_DB_PASSWORD=reminder-db-password
SECRET_DATABASE_URL=reminder-database-url
SECRET_JWT=reminder-jwt-secret
SECRET_ADMIN=reminder-admin-token
SECRET_SMOKE=reminder-smoke-password

gcloud_call() {
    help_command=$1
    shift
    gcloud $help_command --help >/dev/null
    gcloud "$@"
}
has_resource() {
    help_command=$1
    shift
    gcloud_call "$help_command" "$@" >/dev/null 2>&1
}
ensure_secret() {
    secret_name=$1
    secret_value=$2
    if ! has_resource "secrets describe" secrets describe "$secret_name" --project="$PROJECT_ID"; then
        gcloud_call "secrets create" secrets create "$secret_name" --replication-policy=automatic --project="$PROJECT_ID" >/dev/null
    fi
    if ! has_resource "secrets versions access" secrets versions access latest --secret="$secret_name" --project="$PROJECT_ID"; then
        printf '%s' "$secret_value" | gcloud_call "secrets versions add" secrets versions add "$secret_name" --data-file=- --project="$PROJECT_ID" >/dev/null
    fi
}
secret_value() {
    gcloud_call "secrets versions access" secrets versions access latest --secret="$1" --project="$PROJECT_ID"
}

printf 'Preparing demo resources in project %s, region %s.\n' "$PROJECT_ID" "$REGION"
gcloud_call "services enable" services enable run.googleapis.com sqladmin.googleapis.com cloudscheduler.googleapis.com secretmanager.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com iam.googleapis.com --project="$PROJECT_ID"

if ! has_resource "sql instances describe" sql instances describe "$INSTANCE" --project="$PROJECT_ID"; then
    gcloud_call "sql instances create" sql instances create "$INSTANCE" --database-version=POSTGRES_16 --tier=db-f1-micro --edition=ENTERPRISE --region="$REGION" --storage-type=HDD --storage-size=10 --availability-type=ZONAL --project="$PROJECT_ID"
fi

DB_PASSWORD=$(openssl rand -hex 32)
JWT_SECRET_VALUE=$(openssl rand -hex 32)
ADMIN_TOKEN_VALUE=$(openssl rand -hex 32)
SMOKE_PASSWORD=$(openssl rand -hex 24)
ensure_secret "$SECRET_DB_PASSWORD" "$DB_PASSWORD"
ensure_secret "$SECRET_JWT" "$JWT_SECRET_VALUE"
ensure_secret "$SECRET_ADMIN" "$ADMIN_TOKEN_VALUE"
ensure_secret "$SECRET_SMOKE" "$SMOKE_PASSWORD"
DB_PASSWORD=$(secret_value "$SECRET_DB_PASSWORD")
JWT_SECRET_VALUE=$(secret_value "$SECRET_JWT")
ADMIN_TOKEN_VALUE=$(secret_value "$SECRET_ADMIN")
SMOKE_PASSWORD=$(secret_value "$SECRET_SMOKE")

if ! has_resource "sql databases describe" sql databases describe "$DB_NAME" --instance="$INSTANCE" --project="$PROJECT_ID"; then
    gcloud_call "sql databases create" sql databases create "$DB_NAME" --instance="$INSTANCE" --project="$PROJECT_ID"
fi
if ! gcloud_call "sql users list" sql users list --instance="$INSTANCE" --project="$PROJECT_ID" --format='value(name)' 2>/dev/null | grep -Fxq "$DB_USER"; then
    gcloud_call "sql users create" sql users create "$DB_USER" --instance="$INSTANCE" --password="$DB_PASSWORD" --project="$PROJECT_ID" >/dev/null
fi
CONNECTION_NAME=$(gcloud_call "sql instances describe" sql instances describe "$INSTANCE" --project="$PROJECT_ID" --format='value(connectionName)')
DATABASE_URL="postgresql+psycopg://${DB_USER}:${DB_PASSWORD}@/${DB_NAME}?host=/cloudsql/${CONNECTION_NAME}"
ensure_secret "$SECRET_DATABASE_URL" "$DATABASE_URL"

RUNTIME_EMAIL="${RUNTIME_SA}@${PROJECT_ID}.iam.gserviceaccount.com"
if ! has_resource "iam service-accounts describe" iam service-accounts describe "$RUNTIME_EMAIL" --project="$PROJECT_ID"; then
    gcloud_call "iam service-accounts create" iam service-accounts create "$RUNTIME_SA" --display-name="Reminder demo runtime" --project="$PROJECT_ID"
fi
gcloud_call "projects add-iam-policy-binding" projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${RUNTIME_EMAIL}" --role=roles/cloudsql.client --project="$PROJECT_ID" >/dev/null
for secret in "$SECRET_DATABASE_URL" "$SECRET_JWT" "$SECRET_ADMIN"; do
    gcloud_call "secrets add-iam-policy-binding" secrets add-iam-policy-binding "$secret" --member="serviceAccount:${RUNTIME_EMAIL}" --role=roles/secretmanager.secretAccessor --project="$PROJECT_ID" >/dev/null
done

gcloud_call "run deploy" run deploy "$SERVICE" --source . --region="$REGION" --project="$PROJECT_ID" --allow-unauthenticated --max=3 --min=0 --port=8080 --add-cloudsql-instances="$CONNECTION_NAME" --service-account="$RUNTIME_EMAIL" --set-secrets="DATABASE_URL=${SECRET_DATABASE_URL}:latest,JWT_SECRET=${SECRET_JWT}:latest,ADMIN_TOKEN=${SECRET_ADMIN}:latest" --set-env-vars="DEMO_MODE=1,MAX_USERS=200,SCHEDULER_ENABLED=0,AUTO_CREATE_SCHEMA=0,NOTIFICATION_CHANNEL=console"

SERVICE_URL=$(gcloud_call "run services describe" run services describe "$SERVICE" --region="$REGION" --project="$PROJECT_ID" --format='value(status.url)')
ADMIN_TOKEN_VALUE=$(secret_value "$SECRET_ADMIN")
if has_resource "scheduler jobs describe" scheduler jobs describe "$SCHEDULER_JOB" --location="$REGION" --project="$PROJECT_ID"; then
    gcloud_call "scheduler jobs update http" scheduler jobs update http "$SCHEDULER_JOB" --location="$REGION" --project="$PROJECT_ID" --schedule='* * * * *' --time-zone=Etc/UTC --uri="${SERVICE_URL}/admin/tick" --http-method=POST --headers="X-Admin-Token=${ADMIN_TOKEN_VALUE}" --attempt-deadline=60s
else
    gcloud_call "scheduler jobs create http" scheduler jobs create http "$SCHEDULER_JOB" --location="$REGION" --project="$PROJECT_ID" --schedule='* * * * *' --time-zone=Etc/UTC --uri="${SERVICE_URL}/admin/tick" --http-method=POST --headers="X-Admin-Token=${ADMIN_TOKEN_VALUE}" --attempt-deadline=60s
fi

curl -fsS "${SERVICE_URL}/healthz" >/dev/null
AUTH_RESPONSE=$(curl -sS -X POST "${SERVICE_URL}/v1/auth/signup" -H 'Content-Type: application/json' -d "{\"user_id\":\"evaluator-smoke\",\"password\":\"${SMOKE_PASSWORD}\"}")
TOKEN=$(printf '%s' "$AUTH_RESPONSE" | jq -r '.access_token // empty')
if [ -z "$TOKEN" ]; then
    TOKEN=$(curl -fsS -X POST "${SERVICE_URL}/v1/auth/login" -H 'Content-Type: application/json' -d "{\"user_id\":\"evaluator-smoke\",\"password\":\"${SMOKE_PASSWORD}\"}" | jq -r '.access_token')
fi
SEED=$(curl -fsS -X POST "${SERVICE_URL}/v1/demo/seed" -H "Authorization: Bearer ${TOKEN}")
REMINDER_ID=$(printf '%s' "$SEED" | jq -r '.items[0].id')
curl -fsS -X POST "${SERVICE_URL}/v1/reminders/${REMINDER_ID}/test-fire" -H "Authorization: Bearer ${TOKEN}" >/dev/null
EVENTS=$(curl -fsS "${SERVICE_URL}/v1/reminders/${REMINDER_ID}/events" -H "Authorization: Bearer ${TOKEN}")
printf '%s' "$EVENTS" | jq -e '.items | any(.status == "SENT")' >/dev/null
printf 'Demo deployed: %s\nDocs: %s/docs\n' "$SERVICE_URL" "$SERVICE_URL"
