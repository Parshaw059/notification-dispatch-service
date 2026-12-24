"""Validate recipient syntax without contacting external providers."""
import re

_LOCAL = re.compile(r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}")
_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_PHONE = re.compile(r"\+[1-9][0-9]{7,14}")


def valid_email(address: str) -> bool:
    local, _, domain = address.partition("@")
    labels = domain.split(".")
    return (
        len(address) <= 254
        and _LOCAL.fullmatch(local) is not None
        and not local.startswith(".")
        and not local.endswith(".")
        and ".." not in local
        and len(labels) >= 2
        and all(_LABEL.fullmatch(label) for label in labels)
        and len(labels[-1]) >= 2
        and not labels[-1].isdigit()
    )


def validate_recipient(channel: str, recipient: str) -> str:
    if channel == "email":
        if not valid_email(recipient):
            raise ValueError("Supply an email address with a dotted domain.")
    elif not _PHONE.fullmatch(recipient):
        raise ValueError("Supply a phone number with + followed by 8 to 15 digits.")
    return recipient
