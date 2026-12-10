"""Small environment configuration helpers for backend integrations."""

import os
from pathlib import Path

from dotenv import load_dotenv


# Resolve backend/.env independently of the process working directory. Values
# already supplied by the deployment environment take precedence.
BACKEND_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
load_dotenv(BACKEND_ENV_FILE)


class ConfigurationError(RuntimeError):
    """Raised when a required backend integration setting is unavailable."""


def get_msg91_auth_key() -> str:
    value = os.getenv("MSG91_AUTH_KEY", "").strip()
    if not value:
        raise ConfigurationError("MSG91_AUTH_KEY is required to use MSG91 verification.")
    return value
