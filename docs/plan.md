# Delivery plan · 21 December 2026 to 1 January 2027

The target is a working, documented API by 30 December. Reserve 31 December for a short recording and 1 January for final submission. Dates are in India Standard Time. Saturday and Sunday are internship holidays. Count only weekdays as workdays.

| Date | Work | How to verify |
| --- | --- | --- |
| 21 Dec · complete | Set up Python and SQLite, versioned templates, queue storage, migrations, indexes and audit history. | Apply migrations twice, run the three-channel demo and pass the storage tests. |
| 22 Dec · complete | Build the REST API with authentication, consistent errors, template creation and ID lookup, and OpenAPI documentation. | Compare a valid request with a missing credential and a malformed request. Verify the authenticated actor reaches the database. |
| 23 Dec · complete | Add lookup by name, channel and version, placeholder validation, rendering and pagination. | Render an order confirmation. Reject invalid placeholders and duplicate versions. Check a second page. |
| 24 Dec · complete | Add notification submission, paginated listing and a status endpoint. | Return HTTP 202 with a job ID and read its queued state. Reject bad recipients and mismatched channels. |
| 25 Dec · complete | Implement a worker with atomic claims, lease recovery and a local test provider. | Run two workers against one due job. Verify one claim and recover a simulated abandoned lease. |
| 26–27 Dec · holidays | Saturday and Sunday | No internship work scheduled. |
| 28 Dec · Day 6 complete | Connect simulated email, SMS and WhatsApp delivery, add capped exponential retries and apply separate channel limits. | Check generated payloads and error handling. Fill the SMS limit and confirm other channels continue while waiting jobs keep their attempt counts. |
| 29 Dec · Day 7 complete | Add dead-letter review, authorized history access and failure filters. | Verify exhausted and permanent failures stop. Check actor, UTC time and before/after values for each transition. |
| 30 Dec | Finish integration tests and document every route with schemas, errors, pagination and authentication. | Run from a fresh checkout, compare all routes with the OpenAPI file and exercise the examples. |
| 31 Dec | Record a short API walkthrough and review submission materials. | Show a template, a queued job, status, retry, throttling, a dead letter and audit history. Hide credentials and use fictional recipients. |
| 1 Jan · due | Submit the GitHub repository link, API documentation link or file and short recording. | Verify reviewer access to all three items and retain the submission receipt. |

## Daily worksheet · 21 December

Designed and implemented the database schema for a notification dispatch service. Added versioned templates, indexed queue storage and automatic audit records for notification state changes. Tested migrations, invalid data, retry limits and rollback using temporary SQLite databases.

**Technologies used**

Python, SQLite, SQL, unittest, Git, GitHub

## Daily worksheet · 22 December

Built a FastAPI service with a public health check and authenticated endpoints to create and retrieve templates. Connected bearer authentication to the SQLite author field, validated input and standardized error responses. Generated the OpenAPI file and checked Swagger UI. All 9 API tests and 11 storage tests passed locally.

**Technologies used**

Python, FastAPI, Pydantic, SQLite, Uvicorn, HTTPX, unittest, OpenAPI, Swagger UI, Git, GitHub

## Daily worksheet · 23 December

Added template lookup by name, channel and version, filtered pagination and message previews for email, SMS and WhatsApp. Validated placeholders and checked that previews leave the stored template and notification queue unchanged. Updated the OpenAPI documentation and added 10 automated tests. All 30 tests passed locally.

## Daily worksheet · 24 December

Added authenticated APIs to queue email, SMS and WhatsApp notifications, list jobs by channel and status, and check each job using its unique ID. Validated recipients, template channels and message variables before submission. Verified that queued jobs and their audit records survive a database upgrade and that a new job remains available after restarting the API. Updated the OpenAPI documentation and added 11 tests. All 41 tests passed locally.

## Daily worksheet · 25 December

Implemented a background worker for the notification queue and tested it with a local delivery simulator. Verified that two workers competing for one queued notification made a single delivery attempt. Tested recovery after a worker stopped and checked that an expired attempt could not overwrite a newer result. Confirmed each state change in the audit history and verified the final status through the API. All 50 automated tests passed.

## Daily worksheet · 28 December

Connected the background worker to separate email, SMS and WhatsApp adapters and tested personalized messages with a local simulator. Implemented capped exponential backoff for temporary delivery failures and independent per-channel rate limits across workers. Verified that a full SMS channel did not delay email or WhatsApp jobs or consume attempts for waiting messages. All 60 automated tests passed.

## Daily worksheet · 29 December

Added authenticated endpoints for reviewing dead-lettered notifications and each job’s audit history. Implemented filters for channel, failure reason and error code. Verified that permanent failures and exhausted retries stop processing, and that each event shows who changed the state, when it changed and the previous and new values. Confirmed the upgrade preserved existing failed jobs and their history. All 71 automated tests passed.
