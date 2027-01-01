from datetime import datetime
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.models import Channel, NotificationStatus


class NotificationCreate(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=128)
    channel: Channel
    recipient: str = Field(min_length=3, max_length=320)
    subject: str | None = Field(default=None, max_length=255)
    message: str = Field(min_length=1, max_length=10000)

    @field_validator("recipient")
    @classmethod
    def validate_recipient(cls, value: str, info):
        channel = info.data.get("channel")
        if channel == Channel.email and ("@" not in value or "." not in value.rsplit("@", 1)[-1]):
            raise ValueError("A valid email address is required for email notifications.")
        if channel in (Channel.sms, Channel.whatsapp) and not value.startswith("+"):
            raise ValueError("Phone numbers must use international format, e.g. +14155552671.")
        return value


class NotificationRead(BaseModel):
    id: int
    idempotency_key: str
    channel: Channel
    recipient: str
    subject: str | None
    message: str
    status: NotificationStatus
    attempts: int
    provider_message_id: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class NotificationAccepted(BaseModel):
    notification: NotificationRead
    message: str
