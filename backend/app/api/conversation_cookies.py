import hashlib
import hmac
import re
import secrets

from fastapi import HTTPException, Request, Response

from app.config import get_conversation_settings


_BROWSER_IDENTITY_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}\Z")


def browser_identity_cookie_name() -> str:
    return f"{get_conversation_settings().cookie_prefix}_browser"


def session_credential_cookie_name(business_id: int) -> str:
    settings = get_conversation_settings()
    return f"{settings.cookie_prefix}_session_{business_id}"


def csrf_cookie_name(business_id: int) -> str:
    settings = get_conversation_settings()
    return f"{settings.cookie_prefix}_csrf_{business_id}"


def new_browser_identity() -> str:
    return secrets.token_urlsafe(32)


def get_browser_identity(request: Request) -> str | None:
    identity = request.cookies.get(browser_identity_cookie_name())
    if identity and _BROWSER_IDENTITY_PATTERN.fullmatch(identity):
        return identity
    return None


def require_allowed_browser_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin is None or origin.rstrip("/") not in get_conversation_settings().allowed_origins:
        raise HTTPException(status_code=403, detail="Browser origin is not allowed.")


def csrf_token_for_credential(business_id: int, credential: str) -> str:
    message = f"receptiai-csrf-v1\0{business_id}".encode("ascii")
    return hmac.new(
        credential.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


def require_csrf_token(
    request: Request,
    *,
    business_id: int,
    credential: str,
) -> None:
    expected = csrf_token_for_credential(business_id, credential)
    cookie = request.cookies.get(csrf_cookie_name(business_id), "")
    header = request.headers.get("x-csrf-token", "")
    if (
        not re.fullmatch(r"[0-9a-f]{64}", cookie)
        or not re.fullmatch(r"[0-9a-f]{64}", header)
        or not hmac.compare_digest(cookie, expected)
        or not hmac.compare_digest(header, expected)
    ):
        raise HTTPException(status_code=403, detail="CSRF validation failed.")


def get_session_credential(request: Request, business_id: int) -> str | None:
    return request.cookies.get(session_credential_cookie_name(business_id))


def set_session_cookies(
    response: Response,
    *,
    business_id: int,
    identity: str,
    credential: str,
) -> None:
    settings = get_conversation_settings()
    max_age = int(settings.session_ttl.total_seconds())
    cookie_options = {
        "max_age": max_age,
        "path": settings.cookie_path,
        "domain": settings.cookie_domain,
        "secure": settings.cookie_secure,
        "httponly": True,
        "samesite": settings.cookie_samesite,
    }
    csrf_token = csrf_token_for_credential(business_id, credential)
    response.set_cookie(
        key=browser_identity_cookie_name(),
        value=identity,
        **cookie_options,
    )
    response.set_cookie(
        key=session_credential_cookie_name(business_id),
        value=credential,
        **cookie_options,
    )
    response.set_cookie(
        key=csrf_cookie_name(business_id),
        value=csrf_token,
        **cookie_options,
    )
    response.headers["X-CSRF-Token"] = csrf_token
