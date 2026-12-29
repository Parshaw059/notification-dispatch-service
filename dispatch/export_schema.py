"""Export the public API contract without using deployment credentials."""
import json
import os
import secrets
from unittest.mock import patch

from .api import create_app


def schema():
    with patch.dict(os.environ, DISPATCH_TOKEN=secrets.token_hex(32), DISPATCH_ACTOR="schema"):
        os.environ.pop("DISPATCH_REVIEW_TOKEN", None)
        return create_app().openapi()


if __name__ == "__main__":
    print(json.dumps(schema(), indent=2))
