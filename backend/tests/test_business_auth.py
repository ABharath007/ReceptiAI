import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from jwt import InvalidTokenError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.auth.tokens import create_access_token, decode_access_token
from app.auth.tokens import validate_jwt_configuration
from app.database.base import Base
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.user import User
from app.services.auth_service import hash_password, register_user, verify_password
from app.services.business_identity_service import (
    create_business_for_user,
    normalize_business_slug,
    resolve_public_business,
    verify_business_for_public_chat,
)
from app.api.dependencies import require_business_membership


class BusinessIdentityAndAuthTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(
            self.engine,
            tables=[Business.__table__, User.__table__, BusinessMembership.__table__],
        )
        self.db = Session(self.engine)

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(
            self.engine,
            tables=[Business.__table__, User.__table__, BusinessMembership.__table__],
        )
        self.engine.dispose()

    def test_slug_normalization(self):
        self.assertEqual(normalize_business_slug("  Crème & Co.  "), "creme-co")
        with self.assertRaises(ValueError):
            normalize_business_slug("✨")

    def test_registration_hashes_password_and_normalizes_email(self):
        user = register_user(
            self.db,
            email="Owner@Example.com",
            password="a-strong-passphrase",
        )
        self.assertEqual(user.email, "owner@example.com")
        self.assertNotEqual(user.password_hash, "a-strong-passphrase")
        self.assertTrue(verify_password("a-strong-passphrase", user.password_hash))
        self.assertFalse(verify_password("wrong-password", user.password_hash))

    def test_password_hashes_use_unique_salts(self):
        first = hash_password("a-strong-passphrase")
        second = hash_password("a-strong-passphrase")
        self.assertNotEqual(first, second)
        self.assertTrue(verify_password("a-strong-passphrase", first))

    def test_business_creation_generates_unique_slug_and_membership(self):
        owner = register_user(
            self.db,
            email="owner@example.com",
            password="a-strong-passphrase",
        )
        first = create_business_for_user(
            self.db,
            owner_user_id=owner.id,
            name="North Shore Clinic",
            industry="Health",
            phone="111",
            email="clinic@example.com",
        )
        second = create_business_for_user(
            self.db,
            owner_user_id=owner.id,
            name="North Shore Clinic",
            industry="Health",
            phone="222",
            email="clinic2@example.com",
        )
        self.assertEqual(first.slug, "north-shore-clinic")
        self.assertEqual(second.slug, "north-shore-clinic-2")
        self.assertIsNotNone(
            self.db.get(BusinessMembership, (owner.id, first.id))
        )

    def test_custom_slug_conflict_returns_conflict(self):
        owner = register_user(
            self.db,
            email="owner@example.com",
            password="a-strong-passphrase",
        )
        args = dict(
            owner_user_id=owner.id,
            name="Clinic",
            industry="Health",
            phone="111",
            email="clinic@example.com",
            requested_slug="my-clinic",
        )
        create_business_for_user(self.db, **args)
        with self.assertRaises(HTTPException) as raised:
            create_business_for_user(self.db, **args)
        self.assertEqual(raised.exception.status_code, 409)

    def test_public_resolution_requires_verified_status(self):
        owner = register_user(
            self.db,
            email="owner@example.com",
            password="a-strong-passphrase",
        )
        business = create_business_for_user(
            self.db,
            owner_user_id=owner.id,
            name="North Shore Clinic",
            industry="Health",
            phone="111",
            email="clinic@example.com",
        )
        with self.assertRaises(HTTPException) as raised:
            resolve_public_business(self.db, business.slug)
        self.assertEqual(raised.exception.status_code, 404)

        verified = verify_business_for_public_chat(
            self.db, business_id=business.id
        )
        self.assertEqual(verified.public_slug, business.slug)
        resolved = resolve_public_business(self.db, verified.public_slug)
        self.assertEqual(resolved.id, business.id)

    def test_pending_slug_does_not_reserve_a_public_slug(self):
        owner = register_user(
            self.db,
            email="owner@example.com",
            password="a-strong-passphrase",
        )
        pending = create_business_for_user(
            self.db,
            owner_user_id=owner.id,
            name="Desired Public Name",
            industry="Health",
            phone="111",
            email="pending@example.com",
            requested_slug="desired-name",
        )
        verified = create_business_for_user(
            self.db,
            owner_user_id=owner.id,
            name="Verified Identity",
            industry="Health",
            phone="222",
            email="verified@example.com",
        )

        with self.assertRaises(HTTPException) as raised:
            resolve_public_business(self.db, "desired-name")
        self.assertEqual(raised.exception.status_code, 404)

        verified = verify_business_for_public_chat(
            self.db,
            business_id=verified.id,
            requested_slug=pending.slug,
        )
        self.assertEqual(verified.public_slug, "desired-name")
        self.assertEqual(
            resolve_public_business(self.db, "desired-name").id,
            verified.id,
        )

    def test_public_slug_cannot_be_claimed_twice_by_operator(self):
        owner = register_user(
            self.db,
            email="owner@example.com",
            password="a-strong-passphrase",
        )
        businesses = [
            create_business_for_user(
                self.db,
                owner_user_id=owner.id,
                name=f"Clinic {i}",
                industry="Health",
                phone=str(i),
                email=f"clinic{i}@example.com",
            )
            for i in (1, 2)
        ]
        verify_business_for_public_chat(
            self.db,
            business_id=businesses[0].id,
            requested_slug="approved-clinic",
        )
        with self.assertRaises(HTTPException) as raised:
            verify_business_for_public_chat(
                self.db,
                business_id=businesses[1].id,
                requested_slug="approved-clinic",
            )
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(businesses[1].verification_status, "PENDING")

    def test_invalid_jwt_configuration_fails_clearly(self):
        for secret in (None, "short", "x" * 48, "replace-with-random-secret-of-at-least-32-bytes"):
            with self.subTest(secret="missing" if secret is None else "invalid"):
                env = {} if secret is None else {"JWT_SECRET_KEY": secret}
                with patch.dict(os.environ, env, clear=True):
                    with self.assertRaisesRegex(RuntimeError, "JWT_SECRET_KEY"):
                        validate_jwt_configuration()

    def test_jwt_rejects_expired_tokens(self):
        import jwt
        from datetime import datetime, timedelta, timezone

        secret = "a-random-test-secret-with-more-than-32-bytes"
        expired = jwt.encode(
            {
                "sub": "42",
                "iss": "ReceptiAI",
                "aud": "ReceptiAI-API",
                "iat": datetime.now(timezone.utc) - timedelta(minutes=5),
                "exp": datetime.now(timezone.utc) - timedelta(minutes=1),
                "type": "access",
            },
            secret,
            algorithm="HS256",
        )
        with patch.dict(os.environ, {"JWT_SECRET_KEY": secret}):
            with self.assertRaises(InvalidTokenError):
                decode_access_token(expired)

    def test_jwt_rejects_wrong_issuer_audience_and_token_type(self):
        import jwt
        from datetime import datetime, timedelta, timezone

        secret = "claim-test-jwt-key-with-varied-characters-5830"
        now = datetime.now(timezone.utc)
        base_claims = {
            "sub": "42",
            "iss": "ReceptiAI",
            "aud": "ReceptiAI-API",
            "iat": now,
            "exp": now + timedelta(minutes=5),
            "type": "access",
        }
        for changes in (
            {"iss": "OtherIssuer"},
            {"aud": "OtherAudience"},
            {"type": "refresh"},
        ):
            claims = {**base_claims, **changes}
            token = jwt.encode(claims, secret, algorithm="HS256")
            with self.subTest(changes=changes):
                with patch.dict(os.environ, {"JWT_SECRET_KEY": secret}):
                    with self.assertRaises(InvalidTokenError):
                        decode_access_token(token)

    def test_public_resolution_hides_unknown_and_noncanonical_slugs(self):
        for slug in ("missing-business", "Bad Slug"):
            with self.assertRaises(HTTPException) as raised:
                resolve_public_business(self.db, slug)
            self.assertEqual(raised.exception.status_code, 404)

    def test_business_membership_blocks_other_users(self):
        owner = register_user(
            self.db,
            email="owner@example.com",
            password="a-strong-passphrase",
        )
        outsider = register_user(
            self.db,
            email="outsider@example.com",
            password="a-strong-passphrase",
        )
        business = create_business_for_user(
            self.db,
            owner_user_id=owner.id,
            name="Clinic",
            industry="Health",
            phone="111",
            email="clinic@example.com",
        )
        self.assertEqual(
            require_business_membership(business.id, owner, self.db).id,
            business.id,
        )
        with self.assertRaises(HTTPException) as raised:
            require_business_membership(business.id, outsider, self.db)
        self.assertEqual(raised.exception.status_code, 403)

    def test_access_token_is_signed_and_validated(self):
        with patch.dict(
            os.environ,
            {"JWT_SECRET_KEY": "unit-test-jwt-key-with-strong-varied-characters-4827"},
        ):
            token, seconds = create_access_token(42)
            self.assertEqual(seconds, 15 * 60)
            self.assertEqual(decode_access_token(token), 42)
            with self.assertRaises(InvalidTokenError):
                decode_access_token(token + "tampered")


if __name__ == "__main__":
    unittest.main()
