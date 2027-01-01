from app.config import settings
from app.providers.base import DeliveryResult, NotificationProvider


class TwilioProvider(NotificationProvider):
    def __init__(self, channel: str):
        self.channel = channel

    def send(self, recipient: str, message: str, subject: str | None = None) -> DeliveryResult:
        if not settings.twilio_account_sid or not settings.twilio_auth_token:
            raise RuntimeError("Twilio is not configured. Set TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN.")

        from twilio.rest import Client

        client = Client(settings.twilio_account_sid, settings.twilio_auth_token)
        sender = settings.twilio_from_number
        destination = recipient
        if self.channel == "whatsapp":
            sender = settings.twilio_whatsapp_from
            destination = f"whatsapp:{recipient}"

        if not sender:
            raise RuntimeError(f"Twilio sender is not configured for {self.channel}.")

        result = client.messages.create(body=message, from_=sender, to=destination)
        return DeliveryResult(provider_message_id=result.sid)
