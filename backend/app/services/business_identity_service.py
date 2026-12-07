import re
import unicodedata

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.business import Business
from app.models.business_membership import BusinessMembership


PUBLIC_CHAT_VERIFICATION_STATUS = "VERIFIED"
MAX_SLUG_LENGTH = 120
_CANONICAL_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def normalize_business_slug(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Business slug must be text.")

    normalized = unicodedata.normalize("NFKD", value)
    normalized = normalized.encode("ascii", "ignore").decode("ascii")
    normalized = re.sub(r"[^a-zA-Z0-9]+", "-", normalized).lower().strip("-")
    normalized = normalized[:MAX_SLUG_LENGTH].strip("-")

    if not normalized:
        raise ValueError("Business name or slug must contain letters or numbers.")
    return normalized


def _available_slug(db: Session, base: str) -> str:
    candidate = base
    suffix = 2
    while db.scalar(select(Business.id).where(Business.slug == candidate)) is not None:
        suffix_text = f"-{suffix}"
        candidate = f"{base[:MAX_SLUG_LENGTH - len(suffix_text)].rstrip('-')}{suffix_text}"
        suffix += 1
    return candidate


def create_business_for_user(
    db: Session,
    *,
    owner_user_id: int,
    name: str,
    industry: str,
    phone: str,
    email: str,
    address: str | None = None,
    requested_slug: str | None = None,
) -> Business:
    base_slug = normalize_business_slug(requested_slug or name)
    slug = base_slug if requested_slug else _available_slug(db, base_slug)

    for _ in range(5):
        business = Business(
            name=name,
            slug=slug,
            industry=industry,
            phone=phone,
            email=email,
            address=address,
        )
        db.add(business)
        try:
            db.flush()
            db.add(
                BusinessMembership(
                    user_id=owner_user_id,
                    business_id=business.id,
                )
            )
            db.commit()
            db.refresh(business)
            return business
        except IntegrityError as exc:
            db.rollback()
            if requested_slug:
                raise HTTPException(
                    status_code=409,
                    detail="That business identifier is already in use.",
                ) from exc
            slug = _available_slug(db, base_slug)

    raise HTTPException(
        status_code=409,
        detail="Could not allocate a unique public business slug.",
    )


def resolve_public_business(db: Session, slug: str) -> Business:
    if not isinstance(slug, str) or not _CANONICAL_SLUG.fullmatch(slug):
        raise HTTPException(status_code=404, detail="Public business not found.")

    business = db.scalar(select(Business).where(Business.public_slug == slug))
    if business is None:
        raise HTTPException(status_code=404, detail="Public business not found.")

    if (business.verification_status or "").upper() != PUBLIC_CHAT_VERIFICATION_STATUS:
        raise HTTPException(
            status_code=403,
            detail="This business is not eligible for public chat.",
        )
    return business


def verify_business_for_public_chat(
    db: Session,
    *,
    business_id: int,
    requested_slug: str | None = None,
) -> Business:
    """Operator workflow: verify a business and assign its public identity."""
    business = db.scalar(
        select(Business)
        .where(Business.id == business_id)
        .with_for_update()
    )
    if business is None:
        raise HTTPException(status_code=404, detail="Business not found.")

    public_slug = normalize_business_slug(requested_slug or business.slug)
    conflict = db.scalar(
        select(Business.id).where(
            Business.public_slug == public_slug,
            Business.id != business.id,
        )
    )
    if conflict is not None:
        raise HTTPException(
            status_code=409,
            detail="That public business slug is already in use.",
        )
    try:
        business.public_slug = public_slug
        business.verification_status = PUBLIC_CHAT_VERIFICATION_STATUS
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="That public business slug is already in use.",
        ) from exc
    db.refresh(business)
    return business
