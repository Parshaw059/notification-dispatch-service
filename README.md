# Notification Dispatch Service

A backend notification service for e-commerce applications. It accepts notification requests, stores them, and dispatches messages asynchronously through email, SMS, and WhatsApp providers.

## Features

- REST API to submit notifications and check delivery status.
- Email delivery through SMTP.
- SMS and WhatsApp delivery through Twilio.
- Asynchronous processing with Celery and Redis.
- Exponential-backoff retries for provider failures.
- Idempotency keys prevent duplicate requests and reject key reuse with different payloads.
- Delivery lifecycle tracking: queued, processing, sent, and failed.
- Provider abstraction for adding further channels.
- Automated tests and GitHub Actions CI.

## Architecture

Client -> FastAPI -> SQLAlchemy / SQLite -> Celery -> Redis -> Worker -> SMTP or Twilio

The API stores each request before queueing it. Clients receive HTTP 202 Accepted and can poll the status endpoint. Repeating the same logical request with its idempotency key returns the existing record.

## Local setup

Requirements: Python 3.12+, Docker, and Docker Compose.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
cp .env.example .env
docker compose up -d redis
uvicorn app.main:app --reload
```

In a second terminal, start the worker:

```bash
celery -A app.tasks.celery_app worker --loglevel=info
```

Interactive API documentation: http://localhost:8000/docs

## API endpoints

### Submit notification

`POST /api/v1/notifications`

```json
{
  "idempotency_key": "order-1001-confirmation",
  "channel": "email",
  "recipient": "customer@example.com",
  "subject": "Order confirmed",
  "message": "Your order has been confirmed."
}
```

SMS and WhatsApp recipients must use international phone format, for example `+14155552671`. Set `channel` to `sms` or `whatsapp`.

Returns HTTP 202 with a notification record. Reuse the same key only when retrying the same request. Reusing a key with different content returns HTTP 409.

### Check delivery status

`GET /api/v1/notifications/{notification_id}`

Statuses: `queued`, `processing`, `sent`, `failed`.

### Health check

`GET /health`

## Configuration

Copy `.env.example` to `.env`. Configure SMTP settings for email and Twilio account credentials and sender numbers for SMS/WhatsApp. Do not commit real secrets.

## Testing

```bash
pytest -q
```

Tests use an isolated in-memory SQLite database and mock the queue/provider boundary. They do not send real messages.

## Reliability and production notes

- Celery retries provider errors with exponential backoff and a configurable attempt limit.
- Failed records retain the latest error and can be requeued by repeating the same idempotent request.
- Provider acceptance is not proof that a recipient opened or read a message.
- SQLite is for local development; use PostgreSQL for production.
- Configure Redis persistence, authentication, TLS, monitoring and network restrictions for production.
- Add authentication, authorization, request throttling, and appropriate retention policies before exposing the API publicly.
