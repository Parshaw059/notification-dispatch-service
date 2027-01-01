from fastapi import Depends, FastAPI, HTTPException, status
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base, engine, get_db
from app.models import Notification
from app.schemas import NotificationAccepted, NotificationCreate, NotificationRead
from app.services import create_notification
from app.tasks import send_notification

Base.metadata.create_all(bind=engine)

app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    description="Asynchronous multi-channel notification dispatch API.",
)


@app.get("/health")
def health():
    return {"status": "ok", "service": settings.app_name}


@app.post(
    "/api/v1/notifications",
    response_model=NotificationAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def submit_notification(payload: NotificationCreate, db: Session = Depends(get_db)):
    try:
        notification, created = create_notification(db, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if created or notification.status.value == "failed":
        try:
            if not created:
                from app.models import NotificationStatus
                notification.status = NotificationStatus.queued
                notification.error_message = None
                db.commit()
            send_notification.delay(notification.id)
        except Exception as exc:
            from app.models import NotificationStatus
            notification.status = NotificationStatus.failed
            notification.error_message = f"Queue submission failed: {str(exc)[:500]}"
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Notification could not be queued. Retry with the same idempotency key.",
            ) from exc

    return {
        "notification": notification,
        "message": "Notification queued." if created else "Existing idempotent request returned.",
    }


@app.get("/api/v1/notifications/{notification_id}", response_model=NotificationRead)
def get_notification(notification_id: int, db: Session = Depends(get_db)):
    notification = db.get(Notification, notification_id)
    if notification is None:
        raise HTTPException(status_code=404, detail="Notification not found.")
    return notification
