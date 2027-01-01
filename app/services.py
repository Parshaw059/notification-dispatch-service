from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import Notification, NotificationStatus
from app.providers.factory import get_provider


def create_notification(db: Session, payload) -> tuple[Notification, bool]:
    existing = db.query(Notification).filter(
        Notification.idempotency_key == payload.idempotency_key
    ).first()
    if existing:
        same_request = (
            existing.channel == payload.channel
            and existing.recipient == payload.recipient
            and existing.subject == payload.subject
            and existing.message == payload.message
        )
        if not same_request:
            raise ValueError("Idempotency key was already used for a different notification.")
        return existing, False

    notification = Notification(
        idempotency_key=payload.idempotency_key,
        channel=payload.channel,
        recipient=payload.recipient,
        subject=payload.subject,
        message=payload.message,
        status=NotificationStatus.queued,
    )
    db.add(notification)
    db.commit()
    db.refresh(notification)
    return notification, True


def dispatch_notification(db: Session, notification_id: int) -> Notification:
    notification = db.get(Notification, notification_id)
    if notification is None:
        raise LookupError(f"Notification {notification_id} does not exist.")
    if notification.status == NotificationStatus.sent:
        return notification

    notification.status = NotificationStatus.processing
    notification.attempts += 1
    db.commit()

    try:
        result = get_provider(notification.channel).send(
            notification.recipient, notification.message, notification.subject
        )
        notification.provider_message_id = result.provider_message_id
        notification.status = NotificationStatus.sent
        notification.error_message = None
    except Exception as exc:
        notification.error_message = str(exc)[:2000]
        notification.status = NotificationStatus.failed
        db.commit()
        raise

    notification.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(notification)
    return notification
