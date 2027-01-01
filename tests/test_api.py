import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app.tasks import send_notification

TEST_ENGINE = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSession = sessionmaker(bind=TEST_ENGINE, autoflush=False, autocommit=False)


@pytest.fixture()
def client(monkeypatch):
    Base.metadata.create_all(bind=TEST_ENGINE)

    def override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(send_notification, "delay", lambda notification_id: None)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=TEST_ENGINE)


def payload(**overrides):
    data = {
        "idempotency_key": "order-123-notification",
        "channel": "email",
        "recipient": "customer@example.com",
        "subject": "Order confirmed",
        "message": "Your order has been confirmed.",
    }
    data.update(overrides)
    return data


def test_health_endpoint(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_submit_notification_returns_202(client):
    response = client.post("/api/v1/notifications", json=payload())
    assert response.status_code == 202
    assert response.json()["notification"]["status"] == "queued"


def test_idempotent_submission_does_not_create_duplicate(client):
    first = client.post("/api/v1/notifications", json=payload())
    second = client.post("/api/v1/notifications", json=payload())
    assert first.status_code == second.status_code == 202
    assert first.json()["notification"]["id"] == second.json()["notification"]["id"]


def test_invalid_email_is_rejected(client):
    response = client.post(
        "/api/v1/notifications",
        json=payload(recipient="not-an-email"),
    )
    assert response.status_code == 422


def test_phone_number_requires_international_format(client):
    response = client.post(
        "/api/v1/notifications",
        json=payload(channel="sms", recipient="9876543210"),
    )
    assert response.status_code == 422


def test_notification_can_be_retrieved(client):
    created = client.post("/api/v1/notifications", json=payload())
    notification_id = created.json()["notification"]["id"]
    response = client.get(f"/api/v1/notifications/{notification_id}")
    assert response.status_code == 200
    assert response.json()["id"] == notification_id


def test_unknown_notification_returns_404(client):
    response = client.get("/api/v1/notifications/9999")
    assert response.status_code == 404


def test_reusing_idempotency_key_with_different_payload_returns_409(client):
    first = client.post("/api/v1/notifications", json=payload())
    second = client.post(
        "/api/v1/notifications",
        json=payload(message="A different message"),
    )
    assert first.status_code == 202
    assert second.status_code == 409
