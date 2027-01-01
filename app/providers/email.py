import smtplib
from email.message import EmailMessage

from app.config import settings
from app.providers.base import DeliveryResult, NotificationProvider


class EmailProvider(NotificationProvider):
    def send(self, recipient: str, message: str, subject: str | None = None) -> DeliveryResult:
        required = (settings.smtp_host, settings.smtp_username, settings.smtp_password, settings.smtp_from_email)
        if not all(required):
            raise RuntimeError("Email provider is not configured. Set SMTP environment variables.")

        email = EmailMessage()
        email["From"] = settings.smtp_from_email
        email["To"] = recipient
        email["Subject"] = subject or "Notification"
        email.set_content(message)

        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as server:
            server.starttls()
            server.login(settings.smtp_username, settings.smtp_password)
            server.send_message(email)

        return DeliveryResult(provider_message_id="smtp-accepted")
