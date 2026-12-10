import os
import unittest
from unittest.mock import Mock, patch

import httpx

from app.config import ConfigurationError
from app.services.msg91_client import (
    DEFAULT_TIMEOUT_SECONDS,
    MSG91_VERIFY_ACCESS_TOKEN_URL,
    Msg91Client,
    Msg91ProviderError,
    Msg91VerificationRejected,
)


class Msg91ClientTests(unittest.TestCase):
    def setUp(self):
        self.client = Msg91Client(auth_key="test-auth-key")

    @patch("app.services.msg91_client.httpx.post")
    def test_success_returns_validated_e164_identifier_and_sends_documented_contract(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"type": "success", "message": "919999999999"})

        result = self.client.verify_access_token("widget-jwt")

        self.assertEqual(result, "+919999999999")
        post.assert_called_once_with(
            MSG91_VERIFY_ACCESS_TOKEN_URL,
            headers={
                "authkey": "test-auth-key",
                "content-type": "application/json",
                "accept": "application/json",
            },
            json={"access-token": "widget-jwt"},
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )

    @patch("app.services.msg91_client.httpx.post")
    def test_plus_prefixed_identifier_is_preserved(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"type": "success", "message": "+14155552671"})

        self.assertEqual(self.client.verify_access_token("widget-jwt"), "+14155552671")

    @patch("app.services.msg91_client.httpx.post")
    def test_http_200_error_payload_is_rejected(self, post):
        for message in ("Invalid Access Token", "Access Token Already Verified"):
            with self.subTest(message=message):
                post.return_value = Mock(status_code=200, json=lambda message=message: {"type": "error", "message": message})
                with self.assertRaises(Msg91VerificationRejected):
                    self.client.verify_access_token("sensitive-token")

    @patch("app.services.msg91_client.httpx.post")
    def test_missing_or_unexpected_type_is_not_success(self, post):
        for payload in ({"message": "919999999999"}, {"type": "SUCCESS", "message": "919999999999"}):
            with self.subTest(payload=payload):
                post.return_value = Mock(status_code=200, json=lambda payload=payload: payload)
                with self.assertRaises(Msg91VerificationRejected):
                    self.client.verify_access_token("widget-jwt")

    @patch("app.services.msg91_client.httpx.post")
    def test_success_with_invalid_identifier_is_rejected(self, post):
        for identifier in (None, 12345, "", "not-a-phone", "12345"):
            with self.subTest(identifier=identifier):
                post.return_value = Mock(status_code=200, json=lambda identifier=identifier: {"type": "success", "message": identifier})
                with self.assertRaises(Msg91ProviderError):
                    self.client.verify_access_token("widget-jwt")

    @patch("app.services.msg91_client.httpx.post")
    def test_non_200_response_is_provider_error(self, post):
        post.return_value = Mock(status_code=401)

        with self.assertRaises(Msg91ProviderError):
            self.client.verify_access_token("widget-jwt")

    @patch("app.services.msg91_client.httpx.post")
    def test_malformed_json_and_non_object_payload_are_rejected(self, post):
        post.return_value = Mock(status_code=200, json=Mock(side_effect=ValueError("decode error")))
        with self.assertRaises(Msg91ProviderError):
            self.client.verify_access_token("widget-jwt")

        post.return_value = Mock(status_code=200, json=lambda: ["unexpected"])
        with self.assertRaises(Msg91ProviderError):
            self.client.verify_access_token("widget-jwt")

    @patch("app.services.msg91_client.httpx.post")
    def test_timeout_and_connection_failures_are_safe(self, post):
        post.side_effect = httpx.ReadTimeout("contains internal request")
        with self.assertRaisesRegex(Msg91ProviderError, "timed out"):
            self.client.verify_access_token("sensitive-token")

        post.side_effect = httpx.ConnectError("contains internal request")
        with self.assertRaisesRegex(Msg91ProviderError, "could not be reached"):
            self.client.verify_access_token("sensitive-token")

    @patch.dict(os.environ, {"MSG91_AUTH_KEY": ""})
    def test_missing_auth_key_fails_clearly_without_echoing_secret(self):
        with self.assertRaisesRegex(ConfigurationError, "MSG91_AUTH_KEY is required"):
            Msg91Client()

    @patch.dict(os.environ, {"MSG91_AUTH_KEY": "test-env-key"})
    def test_auth_key_loads_from_environment(self):
        client = Msg91Client()
        self.assertEqual(client._auth_key, "test-env-key")

    @patch("app.services.msg91_client.httpx.post")
    def test_token_is_never_in_error_message(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"type": "error", "message": "Invalid Access Token"})
        with self.assertRaises(Msg91VerificationRejected) as raised:
            self.client.verify_access_token("sensitive-token-value")
        self.assertNotIn("sensitive-token-value", str(raised.exception))

    @patch("app.services.msg91_client.httpx.post")
    def test_blank_access_token_fails_without_provider_call(self, post):
        with self.assertRaises(Msg91VerificationRejected):
            self.client.verify_access_token(" ")
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
