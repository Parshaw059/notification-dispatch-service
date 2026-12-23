# Notification Dispatch Service

An order notification service for an ethnic-wear store. The API stores and previews immutable message templates for email, SMS and WhatsApp. Notification delivery, retries and rate limits are upcoming milestones in the [delivery plan](docs/plan.md).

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
kill "$server_pid"
unset DISPATCH_TOKEN
```

The example preview returns `Order ORD-42 confirmed.` in the `text` field. Rendering leaves the stored template and queue unchanged. It never sends a message.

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
| schema_migrations | Applied SQL files and checksums | Add a numbered migration for each change. Editing applied files stops migration. |

Each job starts in `queued`. A claim moves a queued or retrying job to `processing` and increments its attempt counter. Processing can end in `sent`, `retry` or `dead_letter`. The last permitted attempt cannot schedule a retry. Both terminal states are final. The worker will be responsible for checking due times, acquiring leases and applying retry delays.

Indexes support the next due job per channel, expired leases, status lists, template references and ordered event history. Scheduling uses Unix seconds. Events use UTC timestamps and an integer sequence to order changes within the same millisecond.

## Audit boundaries

Open connections through `dispatch.db.connect` with a trusted actor. The API maps a validated bearer token to its configured client identity. Each event captures the old and new status, attempt count, due time, lease expiry and error code. Only short non-sensitive error codes belong in this field. Recipient addresses and template variables stay in the original immutable job. Template versions keep the author and creation time.

Application connections reject manual event inserts. Database triggers reject event edits and deletions. Anyone with administrative control over the SQLite file can change the schema, so protect the database separately. Use fictional data for development and keep database files and credentials out of Git.

## Checks

The test suite uses temporary databases. API tests cover authentication, authorship, validation, duplicate rejection, error handling and schema consistency. It exercises all three channels, version pinning, foreign keys, migration failure and drift, state transitions, retry exhaustion, audit integrity, transaction rollback and the due-job index. Worker transitions are simulated in SQL.
