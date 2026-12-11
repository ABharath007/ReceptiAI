"""Small environment configuration helpers for backend integrations."""

from dataclasses import dataclass
from datetime import timedelta
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from dotenv import load_dotenv


# Resolve backend/.env independently of the process working directory. Values
# already supplied by the deployment environment take precedence.
BACKEND_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
load_dotenv(BACKEND_ENV_FILE)


class ConfigurationError(RuntimeError):
    """Raised when a required backend integration setting is unavailable."""


@dataclass(frozen=True)
class ConversationSettings:
    session_ttl: timedelta
    turn_lease_duration: timedelta
    turn_heartbeat_interval: timedelta
    turn_max_recoveries: int
    cookie_prefix: str
    cookie_secure: bool
    cookie_samesite: str
    cookie_domain: str | None
    cookie_path: str
    allowed_origins: tuple[str, ...]


def _boolean_setting(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"{name} must be a boolean value.")


def _integer_setting(name: str, default: int, minimum: int, maximum: int) -> int:
    value = os.getenv(name, str(default)).strip()
    if not re.fullmatch(r"\d+", value) or not minimum <= int(value) <= maximum:
        raise ConfigurationError(
            f"{name} must be an integer from {minimum} to {maximum}."
        )
    return int(value)


def _validated_origin(value: str) -> str:
    origin = value.strip().rstrip("/")
    if any(character.isspace() or character == "\\" for character in origin):
        raise ConfigurationError("FRONTEND_ALLOWED_ORIGINS contains an invalid origin.")
    try:
        parsed = urlsplit(origin)
        parsed.port
    except ValueError as exc:
        raise ConfigurationError(
            "FRONTEND_ALLOWED_ORIGINS contains an invalid origin."
        ) from exc
    if (
        not origin
        or "*" in origin
        or parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise ConfigurationError("FRONTEND_ALLOWED_ORIGINS contains an invalid origin.")
    return origin


def get_conversation_settings() -> ConversationSettings:
    ttl_value = os.getenv("CONVERSATION_SESSION_TTL_HOURS", "24").strip()
    if not re.fullmatch(r"\d+", ttl_value) or not 1 <= int(ttl_value) <= 72:
        raise ConfigurationError(
            "CONVERSATION_SESSION_TTL_HOURS must be an integer from 1 to 72."
        )

    turn_lease_seconds = _integer_setting(
        "CONVERSATION_TURN_LEASE_SECONDS", 90, 2, 86400
    )
    turn_heartbeat_seconds = _integer_setting(
        "CONVERSATION_TURN_HEARTBEAT_SECONDS",
        min(20, turn_lease_seconds - 1),
        1,
        turn_lease_seconds - 1,
    )
    turn_max_recoveries = _integer_setting(
        "CONVERSATION_TURN_MAX_RECOVERIES", 3, 0, 100
    )

    cookie_prefix = os.getenv("CONVERSATION_COOKIE_PREFIX", "receptiai").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", cookie_prefix):
        raise ConfigurationError("CONVERSATION_COOKIE_PREFIX is invalid.")

    cookie_samesite = os.getenv(
        "CONVERSATION_COOKIE_SAMESITE", "lax"
    ).strip().casefold()
    if cookie_samesite not in {"lax", "strict", "none"}:
        raise ConfigurationError(
            "CONVERSATION_COOKIE_SAMESITE must be lax, strict, or none."
        )

    cookie_secure = _boolean_setting("CONVERSATION_COOKIE_SECURE", True)
    if cookie_samesite == "none" and not cookie_secure:
        raise ConfigurationError(
            "Secure cookies are required when SameSite is none."
        )

    cookie_domain = os.getenv("CONVERSATION_COOKIE_DOMAIN", "").strip() or None
    if cookie_domain and (
        not re.fullmatch(
            r"\.?[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?",
            cookie_domain,
        )
        or ".." in cookie_domain
    ):
        raise ConfigurationError("CONVERSATION_COOKIE_DOMAIN is invalid.")

    cookie_path = os.getenv("CONVERSATION_COOKIE_PATH", "/").strip()
    if not re.fullmatch(r"/[A-Za-z0-9/_-]*", cookie_path):
        raise ConfigurationError("CONVERSATION_COOKIE_PATH is invalid.")

    raw_origins = os.getenv(
        "FRONTEND_ALLOWED_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000",
    )
    origins = tuple(
        dict.fromkeys(
            _validated_origin(value)
            for value in raw_origins.split(",")
            if value.strip()
        )
    )

    return ConversationSettings(
        session_ttl=timedelta(hours=int(ttl_value)),
        turn_lease_duration=timedelta(seconds=turn_lease_seconds),
        turn_heartbeat_interval=timedelta(seconds=turn_heartbeat_seconds),
        turn_max_recoveries=turn_max_recoveries,
        cookie_prefix=cookie_prefix,
        cookie_secure=cookie_secure,
        cookie_samesite=cookie_samesite,
        cookie_domain=cookie_domain,
        cookie_path=cookie_path,
        allowed_origins=origins,
    )


def get_msg91_auth_key() -> str:
    value = os.getenv("MSG91_AUTH_KEY", "").strip()
    if not value:
        raise ConfigurationError("MSG91_AUTH_KEY is required to use MSG91 verification.")
    return value
