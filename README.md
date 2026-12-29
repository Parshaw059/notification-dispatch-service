# Notification Dispatch Service

An order notification service for an ethnic-wear store. The API stores and previews email, SMS and WhatsApp templates, accepts jobs into a persistent SQLite queue and reports their current status. The worker simulates channel delivery, retries temporary failures and enforces a separate limit for each channel. See the [delivery plan](docs/plan.md).

## Run locally on macOS or Linux

Use Python 3.11+ with SQLite 3.38+ and JSON support. Run these commands from the repository root in one terminal.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m dispatch migrate
python -m unittest discover -v
export DISPATCH_ACTOR='client:store'
export DISPATCH_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
python -m uvicorn dispatch.api:create_app --factory --host 127.0.0.1 --port 8000 &
server_pid=$!
```

Wait for startup, then use the same terminal for the examples below. The CLI creates `dispatch.sqlite3` and checks existing migration checksums on subsequent runs. For a custom path, set `DISPATCH_DB` before startup and run `python -m dispatch migrate --db "$DISPATCH_DB"` on that path.

## Try the API

[OpenAPI file](docs/openapi.json) · [Local Swagger UI](http://127.0.0.1:8000/docs) · [Local JSON schema](http://127.0.0.1:8000/openapi.json)

| Method | Path | Authentication | Result |
| --- | --- | --- | --- |
| GET | `/health` | Public | 200 if the API process is running |
| POST | `/v1/templates` | Bearer token | 201 with the stored template and a Location header |
| GET | `/v1/templates` | Bearer token | 200 with a filtered page of versions |
| GET | `/v1/templates/lookup` | Bearer token | 200 for an exact name, channel and version, or 404 if missing |
| POST | `/v1/templates/{template_id}/render` | Bearer token | 200 with a plain-text preview, 404 for an unknown ID or 422 for invalid variables |
| GET | `/v1/templates/{template_id}` | Bearer token | 200 with one template, or 404 for an unknown ID |
| POST | `/v1/notifications` | Bearer token | 202 with a new job ID and a Location header for polling |
| GET | `/v1/notifications` | Bearer token | 200 with paginated job summaries filtered by channel, status or current error code |
| GET | `/v1/notifications/{job_id}/status` | Bearer token | 200 with the current job state, 404 for an unknown UUID |
| GET | `/v1/dead-letters` | Review token | 200 with a page of terminal failures, newest failure first |
| GET | `/v1/notifications/{job_id}/history` | Review token | 200 with a page of state changes, 404 for an unknown UUID |

```bash
base=http://127.0.0.1:8000
curl -i "$base/health"
curl -i "$base/v1/templates/1"
curl -i -X POST "$base/v1/templates" \
  -H "Authorization: Bearer $DISPATCH_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"order_confirmed","channel":"email","version":1,"body":"Order {order_id} confirmed."}'
# Use the returned Location path if your ID differs.
curl -i -H "Authorization: Bearer $DISPATCH_TOKEN" "$base/v1/templates/1"
curl -i -H "Authorization: Bearer $DISPATCH_TOKEN" \
  "$base/v1/templates?channel=email&page=1&page_size=10"
curl -i -H "Authorization: Bearer $DISPATCH_TOKEN" \
  "$base/v1/templates/lookup?name=order_confirmed&channel=email&version=1"
curl -i -X POST "$base/v1/templates/1/render" \
  -H "Authorization: Bearer $DISPATCH_TOKEN" \
  -H "Content-Type: application/json" -d '{"variables":{"order_id":"ORD-42"}}'
# Queue an email using the template created above. Use its actual ID if different.
job=$(curl -fsS -X POST "$base/v1/notifications" \
  -H "Authorization: Bearer $DISPATCH_TOKEN" -H "Content-Type: application/json" \
  -d '{"template_id":1,"channel":"email","recipient":"buyer@example.invalid","variables":{"order_id":"ORD-42"}}')
echo "$job"
job_id=$(echo "$job" | python -c 'import json,sys; print(json.load(sys.stdin)["job_id"])')
curl -i -H "Authorization: Bearer $DISPATCH_TOKEN" "$base/v1/notifications/$job_id/status"
curl -i -H "Authorization: Bearer $DISPATCH_TOKEN" \
  "$base/v1/notifications?status=queued&channel=email&page=1&page_size=10"
kill "$server_pid"
unset DISPATCH_TOKEN
```

The example preview returns `Order ORD-42 confirmed.` in the `text` field. Rendering leaves the stored template and queue unchanged. It never sends a message.

### Notification queue

Run migrations again when upgrading an earlier database. The third migration adds indexes for listing jobs. The API uses one configured service identity with access to the entire queue.

- Select the ID of an immutable template version. Supply its matching channel and the exact variables required for rendering. Submit an empty object for a static template.
- The email check accepts common ASCII addresses with an unquoted local part and dotted domain. SMS and WhatsApp use `+` and 8 to 15 digits, starting with a nonzero digit. These are syntax checks only.
- A successful POST commits the new job and its initial audit event together. HTTP 202 means the job is queued. Delivery requires a separate worker. Each accepted request creates a new job, including repeated submissions.
- Save the returned `job_id` or follow the `Location` header. The status response includes the channel, template ID, state, attempt counts, creation time, eligibility time and error code. Neither status nor list responses include recipient addresses or template variables.
- Filter the list by `channel` or `status`, or combine both. Page numbering starts at 1. Page size defaults to 20 and is capped at 100. Results use descending creation time with ascending job IDs for ties. Each page reflects its own database snapshot, so new submissions or state changes can shift entries between requests.
- A missing template or unknown job returns 404. Invalid recipients, channel mismatches, malformed UUIDs and invalid variables return 422. Invalid submissions create no queue entries.

### Review failures and audit history

Run migrations before starting the API. Migration 006 creates a read-only view of terminal failures, including jobs from before the upgrade. It does not duplicate message data or change stored jobs.

By default the single service token can also review failures. To separate duties, set `DISPATCH_REVIEW_TOKEN` to a different random token of at least 32 printable, non-space ASCII characters **before starting the API**. In this mode the review token only reads the two review routes. A service token on a review route returns 403. Missing or invalid credentials return 401. The ordinary service token still reads operational job statuses and error codes.

Use a fictional order in a fresh database. Run these commands in the API terminal after submitting a job and before stopping the server in the quick start. Stop any continuously running worker first so that this test worker gets the queued job.

```bash
python -m dispatch.worker --simulate --once --simulate-result rejected
review_token="${DISPATCH_REVIEW_TOKEN:-$DISPATCH_TOKEN}"
curl -fsS -H "Authorization: Bearer $review_token" \
  "$base/v1/dead-letters?channel=email&reason=permanent&error_code=PROVIDER_REJECTED"
curl -fsS -H "Authorization: Bearer $review_token" \
  "$base/v1/notifications/$job_id/history?page=1&page_size=20"
unset review_token
```

- A rejected first attempt produces three events in order, `queued`, `processing` and `dead_letter`. The job remains terminal. Reading its history never resubmits it.
- Both review routes accept `page` and `page_size` with defaults of 1 and 20 and a maximum page size of 100. A page past the end returns an empty list. The history is in ascending event sequence, even when timestamps tie.
- Each event includes the actor, UTC time, sequence, previous snapshot and current snapshot. Only creation has a null previous snapshot. Each snapshot contains status, attempts, next eligible time, lease expiry and error code. Recipient and message data are excluded.
- The dead-letter list accepts exact `channel`, `reason` and `error_code` filters. The reason is `permanent` for invalid messages and provider rejections, even on the last attempt. Other jobs that reached their attempt limit are `exhausted`. Unclassified historical failures are `other`. The final sequence and UTC failure time link the entry to its last history event.
- To find temporary failures still scheduled for retry, use `GET /v1/notifications?status=retry&error_code=PROVIDER_TEMPORARY` with the service token. The filter checks the current code only. Earlier errors remain in history.
- Supported worker error codes are `PROVIDER_REJECTED`, `INVALID_MESSAGE`, `PROVIDER_TEMPORARY` and `LEASE_EXPIRED`. Invalid filter formats and malformed IDs return 422.

### Run the local queue worker

Use a development database with fictional recipients. The simulator records successful test jobs as `sent` and never contacts an email, SMS or WhatsApp provider. It prints the worker ID, job ID and outcome without the recipient or message.

After queuing a test job, run these commands from the project root in a second terminal. If you use a custom database, set the same `DISPATCH_DB` in both terminals.

```bash
source .venv/bin/activate
python -m dispatch migrate --db "${DISPATCH_DB:-dispatch.sqlite3}"
python -m dispatch.worker --simulate --once
```

Omit `--once` for continuous polling. The worker waits one second when idle. Stop it with Ctrl+C. Use `--lease-seconds 60` to set the claim duration in seconds. The default is 60. Each process gets a distinct audit identity.

1. The worker starts a short SQLite write transaction, handles up to 100 expired claims and reserves the earliest due job. It increments the attempt counter and commits before rendering the pinned template or calling the simulator.
2. A successful simulation moves the job to `sent`. Temporary failures retry after 30, 60, 120 and 240 seconds with the default five attempts. Larger budgets double the delay up to a 900-second cap. Permanent errors and exhausted attempts move to `dead_letter`.
3. If a worker stops, a later poll recovers the expired job for retry or marks it exhausted. The attempt number and lease deadline guard completion. A stale result reports `lease_lost` without changing the newer attempt.
4. Poll the job's status URL to see the result. Each state change has an audit entry. An idle worker returns `idle` in single-poll mode.

Two workers can compete for one due job, but only one can reserve the current attempt. Recovery permits another attempt if a process stops after provider acceptance and before recording completion. Future external providers should use the stable job ID as an idempotency key where supported.

### Channel adapters and simulated responses

The email adapter builds a MIME message with a text body. The SMS adapter creates a JSON request with a destination and body. The WhatsApp adapter builds a JSON text request using the international number without its leading plus sign. The adapters reuse the job ID as a stable request key. The local transport simulates acceptance or rejection without using credentials or making external requests. A simulated `sent` status does not confirm real delivery.

To exercise a specific response on the next eligible job in a development database, choose one command per test.

```bash
python -m dispatch.worker --simulate --once --simulate-result accepted
python -m dispatch.worker --simulate --once --simulate-result temporary
python -m dispatch.worker --simulate --once --simulate-result timeout
python -m dispatch.worker --simulate --once --simulate-result rejected
```

The local provider contract treats a 2xx result as accepted. Connection failures, timeouts, 408, 429 and 5xx trigger exponential backoff when attempts remain. Other responses are permanent rejections. The failed job's status reports a short error code. Payloads and raw provider errors stay out of worker output.

### Per-channel limits

Run `python -m dispatch migrate` before upgrading workers. The fifth migration adds a shared log of claim times. Apply the same configuration to every worker using the database. The defaults below are example development settings.

| Worker setting | Claims in a rolling 60-second window |
| --- | --- |
| `DISPATCH_EMAIL_PER_MINUTE` | 60 |
| `DISPATCH_SMS_PER_MINUTE` | 30 |
| `DISPATCH_WHATSAPP_PER_MINUTE` | 20 |

All values must be positive integers. Every claim reserves a slot in the same transaction as the job state change, including retries and claims interrupted by a worker crash. A channel with no free slot is skipped before claiming. Its jobs retain their attempt count while other channels continue. Restarting a worker preserves the current window. Each slot becomes available again 60 seconds after its claim.

For a quick check, queue two SMS notifications and an email in a fresh database. Run `DISPATCH_SMS_PER_MINUTE=1 python -m dispatch.worker --simulate`. The email and one SMS can finish immediately. The remaining SMS waits for the first slot to expire. Stop with Ctrl+C.

### Template rules

- Use placeholders such as `{order_id}`. Names start with a lowercase English letter and may contain lowercase letters, digits and underscores. Each name can have up to 64 characters. Use at most 64 distinct fields per template.
- Supply exactly the required keys in `variables`, each with a string of 1 to 1,024 characters. Use an empty object for static messages. A repeated placeholder needs just one value.
- Double braces print a literal brace. For example, `{{store}} {item}` becomes `{store} kurta` when the item is `kurta`. Substituted values are treated as plain text. Rendered output is limited to 16,384 characters.
- The list accepts optional exact `name` and `channel` filters. Results use ascending IDs. Page numbers start at 1 and `page_size` defaults to 20 with a maximum of 100. Each response includes `items`, `page`, `page_size`, `total` and `has_next`. Pages past the end are empty.

### Error responses

The unauthenticated request returns 401. Repeating template creation with the same name, channel and version returns 409. The server rejects unsupported channels, blank messages, non-positive versions and unexpected fields with 422. A validation error has this format.

```json
{"error":{"code":"validation_error","message":"Check the request fields.","issues":[{"field":"body.version","reason":"Input should be greater than or equal to 1"}]}}
```

A single configured bearer token represents one service client. Keep it private and use a distinct identity per client when adding multi-client support. The server takes the author from `DISPATCH_ACTOR`. A client cannot set it through the JSON payload. The API will not start without both settings. The local demo binds to loopback. Keep tokens out of recordings and Git.

To refresh the contract after editing routes, run `python -m dispatch.export_schema > docs/openapi.json`. The tests compare this file with the live schema. Use `python -m dispatch demo` for a separate, in-memory queue example. It sends no messages.

## Storage design

| Table | Purpose | Key rule |
| --- | --- | --- |
| templates | Versioned channel-specific messages | A new version preserves the wording used by older jobs. |
| notifications | One durable queue entry per notification | The template and notification must use the same channel. |
| notification_events | Ordered state snapshots | Creation and updates write history in the same transaction. |
| delivery_claims | Rolling channel usage | One immutable reservation per job and attempt, with time and worker identity. |
| schema_migrations | Applied SQL files and checksums | Add a numbered migration for each change. Editing applied files stops migration. |

Each job starts in `queued`. A claim moves a queued or retrying job to `processing` and increments its attempt counter. Processing can end in `sent`, `retry` or `dead_letter`. The last permitted attempt cannot schedule a retry. Both terminal states are final. The worker checks due times, acquires leases and applies retry delays.

Indexes support the next due job per channel, expired leases, status lists, template references and ordered event history. Scheduling uses Unix seconds. Events use UTC timestamps and an integer sequence to order changes within the same millisecond.

## Audit boundaries

Open connections through `dispatch.db.connect` with a trusted actor. The API maps a validated bearer token to its configured client identity. Each event captures the old and new status, attempt count, due time, lease expiry and error code. Only short non-sensitive error codes belong in this field. Recipient addresses and template variables stay in the original immutable job. Template versions keep the author and creation time.

Application connections reject manual event inserts. Database triggers reject event edits and deletions. Anyone with administrative control over the SQLite file can change the schema, so protect the database separately. Use fictional data for development and keep database files and credentials out of Git.

## Checks

The test suite uses temporary databases. API tests cover authentication, authorship, validation, duplicate rejection, error handling and schema consistency. It exercises all three channels, version pinning, foreign keys, migration failure and drift, state transitions, retry exhaustion, audit integrity, transaction rollback and the due-job index. Worker tests also cover simultaneous claims, expired leases, stale results and simulated provider outcomes.
