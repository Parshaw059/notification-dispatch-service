"""Channel-specific payloads and a local provider contract. No network transport."""
from dataclasses import dataclass
from email.message import EmailMessage
from email.policy import SMTP
import json


@dataclass(frozen=True)
class Message:
    job_id: str
    channel: str
    recipient: str
    text: str


class TemporaryFailure(Exception):
    """The provider could not accept this attempt."""


class RejectedMessage(Exception):
    """The provider rejected this message permanently."""


@dataclass(frozen=True)
class Request:
    channel: str
    idempotency_key: str
    content_type: str
    body: bytes


def email_request(message):
    mail = EmailMessage(policy=SMTP)
    mail["From"] = "orders@example.invalid"
    mail["To"] = message.recipient
    mail["Subject"] = "Order update"
    mail["Message-ID"] = f"<{message.job_id}@example.invalid>"
    mail.set_content(message.text)
    return Request("email", message.job_id, "message/rfc822", mail.as_bytes())


def sms_request(message):
    payload = {"to": message.recipient, "body": message.text}
    return Request("sms", message.job_id, "application/json", json.dumps(payload).encode())


def whatsapp_request(message):
    payload = {"messaging_product": "whatsapp", "to": message.recipient.lstrip("+"),
               "type": "text", "text": {"body": message.text}}
    return Request("whatsapp", message.job_id, "application/json", json.dumps(payload).encode())


ADAPTERS = {"email": email_request, "sms": sms_request, "whatsapp": whatsapp_request}


def deliver(message, transport):
    """Build one request. The transport returns a numeric acceptance status."""
    if not message.text.strip() or message.channel not in ADAPTERS:
        raise RejectedMessage("invalid message")
    request = ADAPTERS[message.channel](message)
    try:
        status = transport(request)
    except (TimeoutError, ConnectionError) as exc:
        raise TemporaryFailure("transport unavailable") from exc
    if 200 <= status < 300:
        return
    if status in (408, 429) or 500 <= status < 600:
        raise TemporaryFailure("provider unavailable")
    raise RejectedMessage("request rejected")


SIMULATED_RESPONSES = {"accepted": 202, "temporary": 503, "rejected": 400, "timeout": None}


def simulate(message, *, outcome="accepted"):
    """Exercise the real encoders in memory, without transmitting or logging the body."""
    def local_transport(request):
        status = SIMULATED_RESPONSES[outcome]
        if status is None:
            raise TimeoutError
        return status

    deliver(message, local_transport)
