# Evaluation demo deployment

Prerequisites: Google Cloud billing enabled, a billing budget alert configured, `gcloud auth login`, and `openssl`, `curl`, and `jq` installed. The script defaults to `asia-south1`. It provisions Cloud SQL Postgres 16 on `db-f1-micro` with 10 GB HDD storage and no HA. This evaluation tier is not a production capacity recommendation.

```sh
export PROJECT_ID="your-project-id"
export REGION="asia-south1"
./deploy.sh
```

The script creates Cloud Run, Cloud SQL, Cloud Scheduler, Secret Manager, and the required runtime/build identity resources. It stores database, JWT, admin, and smoke-test credentials in Secret Manager. It uses no Memorystore or VPC connector. Re-running updates the service and scheduler job and skips resources that already exist. It runs a health check and an authenticated seed, test-fire, and events smoke test.

## Evaluator flow

Open the printed `/docs` URL. Sign up or log in at `/v1/auth/signup` or `/v1/auth/login`, then click **Authorize** and enter the returned JWT bearer token. Try `POST /v1/demo/seed`, list reminders, call `POST /v1/reminders/{id}/test-fire`, and inspect `GET /v1/reminders/{id}/events`. Cloud Scheduler calls the protected `/admin/tick` once a minute.

## Teardown

```sh
export PROJECT_ID="your-project-id"
export REGION="asia-south1"
./teardown.sh
```

Type `DELETE <PROJECT_ID>` when prompted. Cloud SQL continues to incur charges until its instance is deleted. Budget alerts notify you; they do not cap spending. The demo sends notifications to the console and is limited to 200 users and 50 reminders per user.
