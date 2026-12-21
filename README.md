# Notification Dispatch Service

A queue-backed service for an ethnic-wear store. The first milestone stores order notifications for email, SMS and WhatsApp and records the history of each job.

**21 December 2026 · Data layer complete**

The local demo queues three fictional order confirmations. It sends no messages. API routes, provider integrations, worker scheduling and rate enforcement are planned in the [daily delivery plan](docs/plan.md).

## Run locally

Use Python 3.11+ with SQLite 3.38+ and JSON support. This milestone uses the standard library only. From the project root on macOS or Linux, run

```bash
python3 -m dispatch migrate
python3 -m dispatch demo
python3 -m unittest discover -v
```

The first command creates `dispatch.sqlite3`. Run it again to check that no migration is pending. To choose another file, use `python3 -m dispatch migrate --db sample.sqlite3`. The demo uses a separate in-memory database. Expect three IDs, each with a first event showing a null previous state, a queued current state, a UTC timestamp and an actor.

## Storage design

| Table | Purpose | Key rule |
| --- | --- | --- |
| templates | Versioned channel-specific messages | A new version preserves the wording used by older jobs. |
| notifications | One durable queue entry per notification | The template and notification must use the same channel. |
| notification_events | Ordered state snapshots | Creation and updates write history in the same transaction. |
| schema_migrations | Applied SQL files and checksums | Add a numbered migration for each change. Editing applied files stops migration. |

Each job starts in `queued`. A claim moves a queued or retrying job to `processing` and increments its attempt counter. Processing can end in `sent`, `retry` or `dead_letter`. The last permitted attempt cannot schedule a retry. Both terminal states are final. The worker will be responsible for checking due times, acquiring leases and applying retry delays.

Indexes support the next due job per channel, expired leases, status lists, template references and ordered event history. Scheduling uses Unix seconds. Events use UTC timestamps and an integer sequence to order changes within the same millisecond.

## Audit boundaries

Open connections through `dispatch.db.connect` with a trusted actor. The future API must derive this identity from authentication. Each event captures the old and new status, attempt count, due time, lease expiry and error code. Only short non-sensitive error codes belong in this field. Recipient addresses and template variables stay in the original immutable job. Template versions keep the author and creation time.

Application connections reject manual event inserts. Database triggers reject event edits and deletions. Anyone with administrative control over the SQLite file can change the schema, so protect the database separately. Use fictional data for development and keep database files and credentials out of Git.

## Checks

The test suite uses temporary databases. It exercises all three channels, version pinning, foreign keys, migration failure and drift, state transitions, retry exhaustion, audit integrity, transaction rollback and the due-job index. Worker transitions are simulated in SQL.
