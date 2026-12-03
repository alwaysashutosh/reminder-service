# Architecture

```mermaid
flowchart LR
  Client[Client] --> API[FastAPI API]
  API --> PG[(PostgreSQL)]
  API --> Redis[(Redis: cache and rate limits)]
  Scheduler[Scheduler process] --> PG
  Scheduler --> Redis
  Redis --> Worker[Worker process]
  Worker --> PG
  Worker --> SMTP[MailHog / SMTP]
  Worker --> DLQ[(Redis dead-letter list)]
```

```mermaid
sequenceDiagram
  participant S as Scheduler
  participant P as PostgreSQL
  participant R as Redis
  participant W as Worker
  participant N as Notifier
  S->>P: Lock due reminders (FOR UPDATE SKIP LOCKED)
  S->>P: Insert unique QUEUED event and advance next_fire_at
  S->>R: Publish event id to ready list
  W->>R: Claim job with visibility lease
  W->>P: Lock event and increment attempts
  W->>N: Send notification
  alt send succeeds
    W->>P: Mark SENT, schedule follow-up for +1 day
    W->>R: Acknowledge claimed job
  else send fails
    W->>P: Keep QUEUED and set exponential retry time
    W->>R: Acknowledge; next worker pass republishes when due
  end
  Note over W,N: After five failed attempts, event becomes FAILED and job enters the dead-letter list
```

The database is the durable source of event state. Redis provides a durable AOF-backed ready list and dead-letter list. A worker claim moves a job to a processing list with a two-minute visibility lease; abandoned claims are returned to ready. Duplicate queue messages are safe at the event-state level because event identity is unique by `(reminder_id, due_date)` and workers lock the event row.

The scheduler polls indexed `next_fire_at` in batches of 500. Separate scheduler replicas use Postgres `SKIP LOCKED`; separate workers lock event rows before sending. Use an external SMTP provider and secret manager in production. MailHog, the push notifier, account signup, and the default JWT secret are development conveniences.
