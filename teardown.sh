#!/bin/sh
set -eu

PROJECT_ID=${PROJECT_ID:-}
REGION=${REGION:-asia-south1}
if [ -z "$PROJECT_ID" ]; then
    printf 'Google Cloud PROJECT_ID: '
    read -r PROJECT_ID
fi
INSTANCE=${INSTANCE:-reminder-pg}
SERVICE=${SERVICE:-monthly-reminder-demo}
SCHEDULER_JOB=${SCHEDULER_JOB:-monthly-reminder-tick}
RUNTIME_SA=${RUNTIME_SA:-reminder-runtime}
RUNTIME_EMAIL="${RUNTIME_SA}@${PROJECT_ID}.iam.gserviceaccount.com"

printf 'Type DELETE %s to remove the demo service, database, scheduler and secrets: ' "$PROJECT_ID"
read -r CONFIRMATION
[ "$CONFIRMATION" = "DELETE $PROJECT_ID" ] || { printf 'Confirmation did not match; nothing deleted.\n'; exit 1; }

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

if has_resource "scheduler jobs describe" scheduler jobs describe "$SCHEDULER_JOB" --location="$REGION" --project="$PROJECT_ID"; then
    gcloud_call "scheduler jobs delete" scheduler jobs delete "$SCHEDULER_JOB" --location="$REGION" --project="$PROJECT_ID" --quiet
fi
if has_resource "run services describe" run services describe "$SERVICE" --region="$REGION" --project="$PROJECT_ID"; then
    gcloud_call "run services delete" run services delete "$SERVICE" --region="$REGION" --project="$PROJECT_ID" --quiet
fi
if has_resource "sql instances describe" sql instances describe "$INSTANCE" --project="$PROJECT_ID"; then
    gcloud_call "sql instances delete" sql instances delete "$INSTANCE" --project="$PROJECT_ID" --quiet
fi
for secret in reminder-db-password reminder-database-url reminder-jwt-secret reminder-admin-token reminder-smoke-password; do
    if has_resource "secrets describe" secrets describe "$secret" --project="$PROJECT_ID"; then
        gcloud_call "secrets delete" secrets delete "$secret" --project="$PROJECT_ID" --quiet
    fi
done
if has_resource "iam service-accounts describe" iam service-accounts describe "$RUNTIME_EMAIL" --project="$PROJECT_ID"; then
    gcloud_call "iam service-accounts delete" iam service-accounts delete "$RUNTIME_EMAIL" --project="$PROJECT_ID" --quiet
fi
printf 'Demo resources deleted.\n'
