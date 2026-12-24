"""REST API for the dispatch service. Start with uvicorn --factory dispatch.api:create_app."""
import os
import secrets
import sqlite3
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator
from starlette.exceptions import HTTPException as HTTPError

from .db import (connect, enqueue, notification_page, notification_status, publish,
                 template_page, template_version, transaction)
from .recipients import validate_recipient
from .templates import MAX_FIELDS, NAME, TemplateError, placeholders, render

Channel = Literal["email", "sms", "whatsapp"]
TemplateId = Annotated[int, Path(ge=1, le=9223372036854775807)]


class TemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(pattern=f"^{NAME}$", examples=["order_confirmed"])
    channel: Channel
    version: int = Field(strict=True, ge=1, le=2147483647)
    body: str = Field(min_length=1, max_length=4096, examples=["Order {order_id} confirmed."])

    @field_validator("body")
    @classmethod
    def validate_body(cls, body):
        placeholders(body)
        return body


class RenderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    variables: dict[Annotated[str, Field(pattern=f"^{NAME}$")],
                    Annotated[str, Field(min_length=1, max_length=1024)]] = Field(
        max_length=MAX_FIELDS, examples=[{"order_id": "ORD-42"}],
        description="Supply one string value for each distinct placeholder."
    )


JobState = Literal["queued", "processing", "retry", "sent", "dead_letter"]


class NotificationInput(RenderInput):
    template_id: int = Field(strict=True, ge=1, le=9223372036854775807)
    channel: Channel
    recipient: str = Field(min_length=1, max_length=254, examples=["buyer@example.invalid"],
                           description="Email address or international phone number with +.")

    @field_validator("recipient")
    @classmethod
    def check_recipient(cls, value: str, info: ValidationInfo) -> str:
        if "channel" in info.data:
            return validate_recipient(info.data["channel"], value)
        return value


class JobStatus(BaseModel):
    job_id: UUID
    template_id: int
    channel: Channel
    status: JobState
    attempts: int
    max_attempts: int
    created_at: int = Field(description="UTC Unix seconds")
    available_at: int | None = Field(description="Eligible time in Unix seconds for queued or retry jobs")
    error_code: str | None


class JobPage(BaseModel):
    items: list[JobStatus]
    page: int
    page_size: int
    total: int
    has_next: bool


class Preview(BaseModel):
    template_id: int
    channel: Channel
    version: int
    text: str


class TemplateRecord(BaseModel):
    id: int
    name: str
    channel: Channel
    version: int
    body: str
    created_by: str
    created_at: int = Field(description="Unix time in seconds")


class TemplatePage(BaseModel):
    items: list[TemplateRecord]
    page: int
    page_size: int
    total: int
    has_next: bool


class Health(BaseModel):
    status: Literal["ok"]


class Issue(BaseModel):
    field: str
    reason: str


class ErrorDetail(BaseModel):
    code: str
    message: str
    issues: list[Issue] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    error: ErrorDetail


def failure(status, code, message, *, issues=(), headers=None):
    detail = ErrorDetail(code=code, message=message, issues=list(issues))
    return JSONResponse(ErrorResponse(error=detail).model_dump(), status, headers=headers)


def install_handlers(app):
    @app.exception_handler(HTTPError)
    async def http_error(request: Request, exc: HTTPError):
        codes = {401: "unauthorized", 404: "not_found", 405: "method_not_allowed",
                 409: "template_exists"}
        return failure(exc.status_code, codes.get(exc.status_code, "request_error"),
                       str(exc.detail), headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        # Omit raw input, which might contain private message data.
        issues = [Issue(field=".".join(map(str, item["loc"])), reason=item["msg"])
                  for item in exc.errors()]
        return failure(422, "validation_error", "Check the request fields.", issues=issues)

    @app.exception_handler(sqlite3.OperationalError)
    async def storage_error(request: Request, exc: sqlite3.OperationalError):
        return failure(503, "storage_unavailable", "Storage is unavailable.")

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        return failure(500, "internal_error", "The request could not be completed.")


def require_template(row):
    if row is None:
        raise HTTPException(404, "Template not found.")
    return TemplateRecord(**dict(row))


def read_template(db, template_id):
    row = db.execute("SELECT * FROM templates WHERE id=?", (template_id,)).fetchone()
    return require_template(row)


def invalid_field(field, message):
    return RequestValidationError([{"loc": ("body", field), "msg": message,
                                    "type": "value_error"}])


def render_checked(template, variables):
    try:
        return render(template.body, variables)
    except TemplateError as exc:
        raise invalid_field("variables", str(exc)) from exc


def create_app():
    token = os.environ.get("DISPATCH_TOKEN", "")
    actor = os.environ.get("DISPATCH_ACTOR", "").strip()
    database = os.environ.get("DISPATCH_DB", "dispatch.sqlite3")
    if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
        raise RuntimeError("Set DISPATCH_TOKEN to a random token of at least 32 characters.")
    if not actor:
        raise RuntimeError("Set DISPATCH_ACTOR to the identity of the API client.")

    app = FastAPI(title="Notification Dispatch Service", version="0.4.0",
                  description="Manage versioned templates, queue order notifications and check their status.")
    install_handlers(app)
    bearer = HTTPBearer(auto_error=False, scheme_name="DispatchToken")

    def authenticate(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        if not credentials or not secrets.compare_digest(
            credentials.credentials.encode(), token.encode()
        ):
            raise HTTPException(401, "A valid bearer token is required.",
                                headers={"WWW-Authenticate": "Bearer"})
        return actor

    protected = {
        401: {"model": ErrorResponse, "description": "Missing or invalid bearer token"},
        422: {"model": ErrorResponse, "description": "Invalid request"},
        503: {"model": ErrorResponse, "description": "Storage unavailable"},
        500: {"model": ErrorResponse, "description": "Unexpected failure"},
    }

    lookup_errors = {**protected, 404: {"model": ErrorResponse,
                                        "description": "Template not found"}}

    @app.get("/health", tags=["Service"])
    def health() -> Health:
        """Check that the API process is running. Does not query storage."""
        return Health(status="ok")

    @app.post("/v1/templates", status_code=201, tags=["Templates"],
              responses={**protected, 409: {"model": ErrorResponse,
                                            "description": "Version already exists"}})
    def create_template(data: TemplateInput, response: Response,
                        principal: str = Depends(authenticate)) -> TemplateRecord:
        """Publish a version. The server records the identity associated with the token."""
        try:
            with connect(database, principal) as db, transaction(db):
                key = publish(db, data.name, data.channel, data.version, data.body)
                record = read_template(db, key)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            raise HTTPException(409, "This template version already exists.") from exc
        response.headers["Location"] = f"/v1/templates/{key}"
        return record

    @app.get("/v1/templates", tags=["Templates"], responses=protected)
    def list_templates(
        page: Annotated[int, Query(ge=1, le=2147483647)] = 1,
        page_size: Annotated[int, Query(ge=1, le=100)] = 20,
        name: Annotated[str | None, Query(pattern=f"^{NAME}$")] = None,
        channel: Channel | None = None,
        principal: str = Depends(authenticate),
    ) -> TemplatePage:
        """List versions by ascending ID. Filters use exact matches."""
        with connect(database, principal) as db:
            rows, total = template_page(db, name=name, channel=channel,
                                        page=page, page_size=page_size)
        return TemplatePage(items=[TemplateRecord(**dict(row)) for row in rows],
                            page=page, page_size=page_size, total=total,
                            has_next=page * page_size < total)

    @app.get("/v1/templates/lookup", tags=["Templates"], responses=lookup_errors)
    def lookup_template(
        name: Annotated[str, Query(pattern=f"^{NAME}$")],
        channel: Channel,
        version: Annotated[int, Query(ge=1, le=2147483647)],
        principal: str = Depends(authenticate),
    ) -> TemplateRecord:
        """Return exactly the requested name, channel and version, without fallback."""
        with connect(database, principal) as db:
            return require_template(template_version(db, name, channel, version))

    @app.get("/v1/templates/{template_id}", tags=["Templates"], responses=lookup_errors)
    def get_template(template_id: TemplateId,
                     principal: str = Depends(authenticate)) -> TemplateRecord:
        """Look up a published template by its numeric ID."""
        with connect(database, principal) as db:
            return read_template(db, template_id)

    @app.post("/v1/templates/{template_id}/render", tags=["Templates"],
              responses=lookup_errors)
    def preview_template(template_id: TemplateId, data: RenderInput,
                         principal: str = Depends(authenticate)) -> Preview:
        """Preview plain text without queuing or sending a notification."""
        with connect(database, principal) as db:
            template = read_template(db, template_id)
        text = render_checked(template, data.variables)
        return Preview(template_id=template.id, channel=template.channel,
                       version=template.version, text=text)

    @app.post("/v1/notifications", status_code=202, tags=["Notifications"],
              responses={**lookup_errors, 202: {
                  "description": "Queued. Poll the Location URL for the latest state.",
                  "headers": {"Location": {"schema": {"type": "string"},
                                           "description": "Status path for this job"}},
              }})
    def submit_notification(data: NotificationInput, response: Response,
                            principal: str = Depends(authenticate)) -> JobStatus:
        """Validate one template version and enqueue a job. Each accepted POST creates a job."""
        with connect(database, principal) as db:
            # Templates are immutable, so validation can run before acquiring the write lock.
            template = read_template(db, data.template_id)
            if data.channel != template.channel:
                raise invalid_field("channel", "Channel must match the selected template.")
            render_checked(template, data.variables)
            with transaction(db):
                job_id = enqueue(db, data.template_id, data.channel, data.recipient, data.variables)
                job = JobStatus(**dict(notification_status(db, job_id)))
        response.headers["Location"] = f"/v1/notifications/{job_id}/status"
        return job

    @app.get("/v1/notifications", tags=["Notifications"], responses=protected)
    def list_notifications(
        page: Annotated[int, Query(ge=1, le=2147483647)] = 1,
        page_size: Annotated[int, Query(ge=1, le=100)] = 20,
        channel: Channel | None = None,
        status: JobState | None = None,
        principal: str = Depends(authenticate),
    ) -> JobPage:
        """List jobs by descending creation time and ascending ID, omitting message data."""
        with connect(database, principal) as db:
            rows, total = notification_page(db, channel=channel, status=status,
                                            page=page, page_size=page_size)
        return JobPage(items=[JobStatus(**dict(row)) for row in rows],
                       page=page, page_size=page_size, total=total,
                       has_next=page * page_size < total)

    @app.get("/v1/notifications/{job_id}/status", tags=["Notifications"],
             responses={**protected, 404: {"model": ErrorResponse,
                                           "description": "Unknown job ID"}})
    def get_notification_status(job_id: UUID, response: Response,
                                principal: str = Depends(authenticate)) -> JobStatus:
        """Read the current delivery state and attempt count of a queued or completed job."""
        with connect(database, principal) as db:
            row = notification_status(db, str(job_id))
        if row is None:
            raise HTTPException(404, "Notification not found.")
        response.headers["Cache-Control"] = "no-store"
        return JobStatus(**dict(row))

    return app
