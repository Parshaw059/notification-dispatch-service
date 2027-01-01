from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import Channel, NotificationStatus
from app.schemas import NotificationCreate
from app.services import create_notification, dispatch_notification
from app.providers.base import DeliveryResult
import app.services as services

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def setup_db():
    Base.metadata.create_all(bind=engine)
    return Session()


def test_create_notification_and_idempotency():
    db = setup_db()
    payload = NotificationCreate(
        idempotency_key="service-test-001",
        channel=Channel.email,
        recipient="user@example.com",
        message="Hello",
    )
    first, created = create_notification(db, payload)
    second, created_again = create_notification(db, payload)
    assert created is True
    assert created_again is False
    assert first.id == second.id
    db.close()
    Base.metadata.drop_all(bind=engine)


def test_dispatch_marks_notification_as_sent(monkeypatch):
    db = setup_db()
    payload = NotificationCreate(
        idempotency_key="service-test-002",
        channel=Channel.email,
        recipient="user@example.com",
        message="Hello",
    )
    notification, _ = create_notification(db, payload)

    class FakeProvider:
        def send(self, recipient, message, subject=None):
            return DeliveryResult(provider_message_id="provider-123")

    monkeypatch.setattr(services, "get_provider", lambda channel: FakeProvider())
    result = dispatch_notification(db, notification.id)
    assert result.status == NotificationStatus.sent
    assert result.provider_message_id == "provider-123"
    assert result.attempts == 1
    db.close()
    Base.metadata.drop_all(bind=engine)


def test_dispatch_records_failure(monkeypatch):
    db = setup_db()
    payload = NotificationCreate(
        idempotency_key="service-test-003",
        channel=Channel.email,
        recipient="user@example.com",
        message="Hello",
    )
    notification, _ = create_notification(db, payload)

    class FailingProvider:
        def send(self, recipient, message, subject=None):
            raise RuntimeError("provider unavailable")

    monkeypatch.setattr(services, "get_provider", lambda channel: FailingProvider())
    try:
        dispatch_notification(db, notification.id)
    except RuntimeError:
        pass
    refreshed = db.get(type(notification), notification.id)
    assert refreshed.status == NotificationStatus.failed
    assert "provider unavailable" in refreshed.error_message
    assert refreshed.attempts == 1
    db.close()
    Base.metadata.drop_all(bind=engine)
