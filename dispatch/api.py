"""REST API for the dispatch service. Start with uvicorn --factory dispatch.api:create_app."""
import os
import secrets
import sqlite3
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as HTTPError

from .db import connect, publish, transaction


class TemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$", examples=["order_confirmed"])
    channel: Literal["email", "sms", "whatsapp"]
    version: int = Field(strict=True, ge=1, le=2147483647)
    body: str = Field(min_length=1, max_length=4096, examples=["Order {order_id} confirmed."])


class TemplateRecord(BaseModel):
    id: int
    name: str
    channel: str
    version: int
    body: str
    created_by: str
    created_at: int = Field(description="Unix time in seconds")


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


def read_template(db, template_id):
    row = db.execute("SELECT * FROM templates WHERE id=?", (template_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Template not found.")
    return TemplateRecord(**dict(row))


def create_app():
    token = os.environ.get("DISPATCH_TOKEN", "")
    actor = os.environ.get("DISPATCH_ACTOR", "").strip()
    database = os.environ.get("DISPATCH_DB", "dispatch.sqlite3")
    if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
        raise RuntimeError("Set DISPATCH_TOKEN to a random token of at least 32 characters.")
    if not actor:
        raise RuntimeError("Set DISPATCH_ACTOR to the identity of the API client.")

    app = FastAPI(title="Notification Dispatch Service", version="0.2.0",
                  description="Create and retrieve immutable templates for order notifications.")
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

    @app.get("/v1/templates/{template_id}", tags=["Templates"],
             responses={**protected, 404: {"model": ErrorResponse,
                                           "description": "Unknown template ID"}})
    def get_template(template_id: Annotated[int, Path(ge=1, le=9223372036854775807)],
                     principal: str = Depends(authenticate)) -> TemplateRecord:
        """Look up a published template by its numeric ID."""
        with connect(database, principal) as db:
            return read_template(db, template_id)

    return app
