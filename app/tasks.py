from celery import Celery

from app.config import settings
from app.database import SessionLocal
from app.services import dispatch_notification

celery_app = Celery(
    "notification_dispatch",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
)


@celery_app.task(
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=settings.max_notification_attempts - 1,
)
def send_notification(self, notification_id: int):
    db = SessionLocal()
    try:
        return dispatch_notification(db, notification_id).id
    finally:
        db.close()
