"""Customer memory persistence.

Current integration status:

- ``get_customer_memory`` is called by the conversation orchestrator for
  verified customers and the result is injected into the agent context.
- ``upsert_customer_memory`` has no production caller yet; nothing in the
  conversation pipeline extracts or writes memories. Records therefore
  only exist when created by tests or future extraction jobs.
"""

import json
from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.customer import Customer
from app.models.customer_memory import CustomerMemory


def get_customer_memory(
    db: Session,
    *,
    business_id: int,
    customer_id: int,
) -> CustomerMemory | None:
    """Load memory only for the exact tenant/customer pair."""
    return db.scalar(
        select(CustomerMemory).where(
            CustomerMemory.business_id == business_id,
            CustomerMemory.customer_id == customer_id,
        )
    )


def upsert_customer_memory(
    db: Session,
    *,
    business_id: int,
    customer_id: int,
    summary: str | None,
    preferences: Mapping[str, Any] | None,
    through_sequence_no: int,
    expected_version: int | None = None,
) -> CustomerMemory | None:
    """Create or advance one memory record, rejecting stale sequence/version writes.

    Empty content is a no-op. Extraction and deciding whether conversational
    content is durable remain the caller's responsibility.
    """
    if (
        not isinstance(through_sequence_no, int)
        or isinstance(through_sequence_no, bool)
        or through_sequence_no < 0
    ):
        raise HTTPException(status_code=422, detail="Invalid customer-memory sequence.")
    if expected_version is not None and (
        not isinstance(expected_version, int)
        or isinstance(expected_version, bool)
        or expected_version < 0
    ):
        raise HTTPException(status_code=422, detail="Invalid customer-memory version.")
    if summary is not None and not isinstance(summary, str):
        raise HTTPException(status_code=422, detail="Customer-memory summary must be text.")

    cleaned_summary = summary.strip() if isinstance(summary, str) else None
    cleaned_summary = cleaned_summary or None
    if not isinstance(preferences, (Mapping, type(None))):
        raise HTTPException(status_code=422, detail="Customer-memory preferences must be an object.")
    cleaned_preferences = dict(preferences or {})
    try:
        json.dumps(cleaned_preferences, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Customer-memory preferences must be JSON serializable.") from None
    if cleaned_summary is None and not cleaned_preferences:
        return None

    customer_exists = db.scalar(
        select(Customer.id).where(
            Customer.id == customer_id,
            Customer.business_id == business_id,
        )
    )
    if customer_exists is None:
        raise HTTPException(status_code=404, detail="Customer not found.")

    for attempt in range(2):
        record = db.scalar(
            select(CustomerMemory)
            .where(
                CustomerMemory.business_id == business_id,
                CustomerMemory.customer_id == customer_id,
            )
            .with_for_update()
        )
        if record is None:
            if expected_version not in (None, 0):
                db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail="Customer memory changed before it could be updated.",
                )
            record = CustomerMemory(
                business_id=business_id,
                customer_id=customer_id,
                summary=cleaned_summary,
                preferences=cleaned_preferences,
                through_sequence_no=through_sequence_no,
                version=1,
            )
            db.add(record)
            try:
                db.commit()
                db.refresh(record)
                return record
            except IntegrityError:
                db.rollback()
                if attempt == 0:
                    continue
                raise

        if expected_version is not None and record.version != expected_version:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Customer memory changed before it could be updated.",
            )
        if through_sequence_no <= record.through_sequence_no:
            db.commit()
            return record

        record.summary = cleaned_summary
        record.preferences = cleaned_preferences
        record.through_sequence_no = through_sequence_no
        record.version += 1
        db.commit()
        db.refresh(record)
        return record

    raise HTTPException(
        status_code=409,
        detail="Could not allocate customer memory for this customer.",
    )
