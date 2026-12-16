"""Development-only WhatsApp simulator inbound endpoint.

Accepts simulated customer messages, runs them through the real
conversation pipeline, and returns the generated assistant reply. No
external provider is contacted; "delivery" means the reply was produced
and persisted as conversation events.

The endpoint is inert unless BOTH ``APP_ENV=development`` and
``WHATSAPP_SIMULATOR_ENABLED=true`` are set, and always answers 404
otherwise.
"""

import os
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_conversation_settings
from app.database.database import get_db
from app.models.business import Business
from app.models.conversation_session import ConversationSession
from app.schemas.whatsapp_simulator import (
    WhatsAppSimInboundRequest,
    WhatsAppSimInboundResponse,
)
from app.services.conversation_orchestrator import orchestrate_conversation
from app.services.conversation_service import (
    WHATSAPP_CHANNEL,
    resume_or_create_conversation_session,
)
from app.services.conversation_turn_service import claim_conversation_turn
from app.services.customer_verification_service import normalize_phone


router = APIRouter(prefix="/dev/whatsapp-sim", tags=["WhatsApp Simulator (dev)"])


def _require_simulator_enabled() -> None:
    if (
        os.getenv("APP_ENV") != "development"
        or os.getenv("WHATSAPP_SIMULATOR_ENABLED") != "true"
    ):
        raise HTTPException(status_code=404, detail="Not found.")


@router.post("/inbound", response_model=WhatsAppSimInboundResponse)
def whatsapp_sim_inbound(
    request: WhatsAppSimInboundRequest,
    db: Session = Depends(get_db),
    _enabled: None = Depends(_require_simulator_enabled),
):
    business = db.scalar(
        select(Business).where(Business.id == request.business_id)
    )
    if business is None:
        raise HTTPException(status_code=404, detail="Business not found.")

    sender_phone = normalize_phone(request.from_phone)
    provider_message_id = (
        request.provider_message_id.strip()
        if request.provider_message_id is not None
        else None
    )
    if provider_message_id is not None and not provider_message_id:
        raise HTTPException(status_code=422, detail="Invalid provider message ID.")

    # The provider message ID doubles as the turn idempotency key so a
    # redelivered webhook replays the stored response without re-executing
    # tools or business operations. Without one, each simulated delivery
    # is a distinct turn.
    idempotency_key = (
        f"wa-sim:{provider_message_id}"
        if provider_message_id is not None
        else f"wa-sim:{uuid4().hex}"
    )

    session = resume_or_create_conversation_session(
        db,
        business.id,
        channel=WHATSAPP_CHANNEL,
        channel_identity=sender_phone,
        expires_in=get_conversation_settings().session_ttl,
    )
    session_id = session.id

    claim = claim_conversation_turn(
        db,
        business_id=business.id,
        session_id=session_id,
        channel=WHATSAPP_CHANNEL,
        message=request.text,
        idempotency_key=idempotency_key,
    )
    if claim.replayed:
        if claim.response is None:
            raise HTTPException(
                status_code=409,
                detail="The completed turn response is unavailable.",
            )
        return WhatsAppSimInboundResponse(
            response=claim.response, replayed=True
        )

    session = db.get(ConversationSession, claim.session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Conversation session not found.")
    result = orchestrate_conversation(
        db,
        business_id=business.id,
        channel=WHATSAPP_CHANNEL,
        session=session,
        message=request.text,
        turn_claim=claim,
    )
    return WhatsAppSimInboundResponse(response=result.response)
