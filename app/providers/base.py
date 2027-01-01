from dataclasses import dataclass


@dataclass
class DeliveryResult:
    provider_message_id: str


class NotificationProvider:
    def send(self, recipient: str, message: str, subject: str | None = None) -> DeliveryResult:
        raise NotImplementedError
