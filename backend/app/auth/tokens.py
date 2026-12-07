import os
from datetime import datetime, timedelta, timezone

import jwt
from jwt import InvalidTokenError


JWT_ALGORITHM = "HS256"
JWT_ISSUER = "ReceptiAI"
JWT_AUDIENCE = "ReceptiAI-API"
DEFAULT_ACCESS_TOKEN_MINUTES = 15
INSECURE_SECRET_VALUES = {
    "replace-with-random-secret-of-at-least-32-bytes",
    "changeme",
    "change-me",
    "secret",
}


def _signing_key() -> str:
    key = os.getenv("JWT_SECRET_KEY", "")
    if (
        len(key.encode("utf-8")) < 32
        or key.strip().casefold() in INSECURE_SECRET_VALUES
        or (len(key) >= 32 and len(set(key)) == 1)
    ):
        raise RuntimeError(
            "JWT_SECRET_KEY must be a non-placeholder random secret with at least "
            "32 bytes. Generate one with Python's secrets.token_urlsafe(48)."
        )
    return key


def access_token_lifetime() -> timedelta:
    try:
        minutes = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", DEFAULT_ACCESS_TOKEN_MINUTES))
    except ValueError as exc:
        raise RuntimeError("ACCESS_TOKEN_EXPIRE_MINUTES must be an integer.") from exc
    if not 1 <= minutes <= 1_440:
        raise RuntimeError("ACCESS_TOKEN_EXPIRE_MINUTES must be between 1 and 1440.")
    return timedelta(minutes=minutes)


def validate_jwt_configuration() -> None:
    """Fail application startup for missing or invalid JWT configuration."""
    _signing_key()
    access_token_lifetime()


def create_access_token(user_id: int) -> tuple[str, int]:
    now = datetime.now(timezone.utc)
    lifetime = access_token_lifetime()
    claims = {
        "sub": str(user_id),
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "iat": now,
        "exp": now + lifetime,
        "type": "access",
    }
    return jwt.encode(claims, _signing_key(), algorithm=JWT_ALGORITHM), int(lifetime.total_seconds())


def decode_access_token(token: str) -> int:
    claims = jwt.decode(
        token,
        _signing_key(),
        algorithms=[JWT_ALGORITHM],
        issuer=JWT_ISSUER,
        audience=JWT_AUDIENCE,
        options={"require": ["sub", "iss", "aud", "iat", "exp", "type"]},
    )
    if claims.get("type") != "access":
        raise InvalidTokenError("Not an access token")
    try:
        user_id = int(claims["sub"])
    except (TypeError, ValueError) as exc:
        raise InvalidTokenError("Invalid subject") from exc
    if user_id <= 0:
        raise InvalidTokenError("Invalid subject")
    return user_id
