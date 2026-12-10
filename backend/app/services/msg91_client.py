"""Minimal server-side client for validating MSG91 OTP Widget access tokens.

MSG91's current API reference documents api.msg91.com for this endpoint. An
older/dashboard-generated snippet in this project used control.msg91.com; the
documented API-reference host is selected here.
"""

import re
from collections.abc import Mapping

import httpx

from app.config import ConfigurationError, get_msg91_auth_key


MSG91_VERIFY_ACCESS_TOKEN_URL = "https://api.msg91.com/api/v5/widget/verifyAccessToken"
DEFAULT_TIMEOUT_SECONDS = 5.0
_PHONE_IDENTIFIER = re.compile(r"\+?[1-9]\d{7,14}\Z")


class Msg91ClientError(RuntimeError):
    """Base class for safe MSG91 client failures."""


class Msg91VerificationRejected(Msg91ClientError):
    """MSG91 rejected the access token or did not return verified identity."""


class Msg91ProviderError(Msg91ClientError):
    """MSG91 could not complete the verification request."""


class Msg91Client:
    def __init__(self, *, auth_key: str | None = None, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        if timeout <= 0:
            raise ValueError("MSG91 timeout must be positive.")
        self._auth_key = auth_key.strip() if auth_key is not None else get_msg91_auth_key()
        if not self._auth_key:
            raise ConfigurationError("MSG91_AUTH_KEY is required to use MSG91 verification.")
        self._timeout = timeout

    def verify_access_token(self, access_token: str) -> str:
        """Validate a Widget token and return its verified phone in E.164 form.

        The token and provider response are deliberately excluded from all
        raised error messages.
        """
        if not isinstance(access_token, str) or not access_token.strip():
            raise Msg91VerificationRejected("MSG91 access-token verification failed.")

        try:
            response = httpx.post(
                MSG91_VERIFY_ACCESS_TOKEN_URL,
                headers={
                    "authkey": self._auth_key,
                    "content-type": "application/json",
                    "accept": "application/json",
                },
                json={"access-token": access_token},
                timeout=self._timeout,
            )
        except httpx.TimeoutException:
            raise Msg91ProviderError("MSG91 verification timed out.") from None
        except httpx.RequestError:
            raise Msg91ProviderError("MSG91 could not be reached.") from None

        if response.status_code != 200:
            raise Msg91ProviderError("MSG91 returned an unsuccessful response.")

        try:
            payload = response.json()
        except (ValueError, TypeError):
            raise Msg91ProviderError("MSG91 returned malformed JSON.") from None

        if not isinstance(payload, Mapping):
            raise Msg91ProviderError("MSG91 returned an unexpected response.")

        if payload.get("type") != "success":
            # MSG91 documents HTTP 200 responses for invalid and already-used
            # tokens. Never interpret the HTTP status alone as verification.
            raise Msg91VerificationRejected("MSG91 access-token verification failed.")

        identifier = payload.get("message")
        if not isinstance(identifier, str):
            raise Msg91ProviderError("MSG91 returned an invalid verified identifier.")
        identifier = identifier.strip()
        if not _PHONE_IDENTIFIER.fullmatch(identifier):
            raise Msg91ProviderError("MSG91 returned an invalid verified identifier.")

        return identifier if identifier.startswith("+") else f"+{identifier}"
