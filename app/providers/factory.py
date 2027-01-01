from app.models import Channel
from app.providers.base import NotificationProvider
from app.providers.email import EmailProvider
from app.providers.twilio import TwilioProvider


def get_provider(channel: Channel) -> NotificationProvider:
    if channel == Channel.email:
        return EmailProvider()
    if channel == Channel.sms:
        return TwilioProvider("sms")
    if channel == Channel.whatsapp:
        return TwilioProvider("whatsapp")
    raise ValueError(f"Unsupported notification channel: {channel}")
