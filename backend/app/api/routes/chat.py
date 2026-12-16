import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.conversation_cookies import (
    get_browser_identity,
    get_session_credential,
    new_browser_identity,
    require_allowed_browser_origin,
    require_csrf_token,
    set_session_cookies,
)
from app.config import get_conversation_settings
from app.database.database import get_db
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.schemas.chat import (
    ChatRequest,
    ChatResponse,
    ConversationHistoryResponse,
)
from app.services.business_identity_service import resolve_public_business
from app.services.conversation_service import (
    WEBSITE_CHANNEL,
    WEB_CHANNEL,
    create_conversation_session,
    find_active_session_by_credential,
    resume_conversation_session,
)
from app.services.conversation_orchestrator import orchestrate_conversation
from app.services.conversation_turn_service import claim_conversation_turn


router = APIRouter(prefix="/chat", tags=["AI Chat"])
logger = logging.getLogger(__name__)


@router.post("/", response_model=ChatResponse)
def chat(
    request: ChatRequest,
    browser_request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db)
):
    require_allowed_browser_origin(browser_request)
    business = resolve_public_business(db, request.business_slug)
    identity = get_browser_identity(browser_request) or new_browser_identity()

    settings = get_conversation_settings()
    credential = get_session_credential(browser_request, business.id)
    session = None
    if credential:
        try:
            require_csrf_token(
                browser_request,
                business_id=business.id,
                credential=credential,
            )
        except HTTPException as exc:
            if exc.status_code == 403:
                recovery_session = find_active_session_by_credential(
                    db,
                    business_id=business.id,
                    credential=credential,
                )
                if (
                    recovery_session is not None
                    and recovery_session.channel in (WEBSITE_CHANNEL, WEB_CHANNEL)
                ):
                    csrf_error = JSONResponse(
                        status_code=403,
                        content={"detail": exc.detail},
                    )
                    set_session_cookies(
                        csrf_error,
                        business_id=business.id,
                        identity=identity,
                        credential=credential,
                    )
                    return csrf_error
            raise
        for channel in (WEBSITE_CHANNEL, WEB_CHANNEL):
            try:
                session = resume_conversation_session(
                    db,
                    business_id=business.id,
                    channel=channel,
                    credential=credential,
                    expires_in=settings.session_ttl,
                )
                break
            except HTTPException as exc:
                if exc.status_code == 404:
                    continue
                if exc.status_code in {409, 410}:
                    break
                raise

    if session is None:
        try:
            session, credential = create_conversation_session(
                db,
                business.id,
                expires_in=settings.session_ttl,
                channel=WEBSITE_CHANNEL,
                channel_identity=identity,
            )
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            return JSONResponse(
                status_code=409,
                content={"detail": exc.detail},
                headers={"Retry-After": "1"},
            )

    try:
        if credential is None:
            raise HTTPException(
                status_code=500,
                detail="Conversation session credentials are unavailable.",
            )
        turn_claim = claim_conversation_turn(
            db,
            business_id=business.id,
            session_id=session.id,
            channel=session.channel,
            message=request.message,
            idempotency_key=idempotency_key,
        )
        if turn_claim.replayed:
            if turn_claim.response is None:
                raise HTTPException(
                    status_code=409,
                    detail="The completed turn response is unavailable.",
                )
            response.headers["Idempotency-Replayed"] = "true"
            set_session_cookies(
                response,
                business_id=business.id,
                identity=identity,
                credential=credential,
            )
            return ChatResponse(response=turn_claim.response)

        session = db.get(ConversationSession, turn_claim.session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Conversation session not found.")
        result = orchestrate_conversation(
            db,
            business_id=business.id,
            channel=session.channel,
            session=session,
            message=request.message,
            turn_claim=turn_claim,
        )
    except HTTPException as exc:
        error_response = JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=exc.headers,
        )
        if credential is not None:
            set_session_cookies(
                error_response,
                business_id=business.id,
                identity=identity,
                credential=credential,
            )
        return error_response
    except Exception as exc:
        logger.error("Conversation request failed (%s).", type(exc).__name__)
        error_response = JSONResponse(
            status_code=500,
            content={"detail": "Conversation processing failed."},
        )
        if credential is not None:
            set_session_cookies(
                error_response,
                business_id=business.id,
                identity=identity,
                credential=credential,
            )
        return error_response

    set_session_cookies(
        response,
        business_id=business.id,
        identity=identity,
        credential=credential,
    )

    return ChatResponse(response=result.response)


@router.get("/history", response_model=ConversationHistoryResponse)
def chat_history(
    browser_request: Request,
    response: Response,
    business_slug: str = Query(...),
    db: Session = Depends(get_db),
):
    """Return customer-visible history for the caller's own anonymous session.

    Read-only: validates Origin and the session credential cookie without
    CSRF (safe method), never creates a session, and does not slide expiry.
    Only user_message/assistant_message events are exposed; tool calls,
    tool results/errors, legacy rows, and all internal metadata are excluded.
    """
    response.headers["Cache-Control"] = "private, no-store"
    require_allowed_browser_origin(browser_request)
    business = resolve_public_business(db, business_slug)
    credential = get_session_credential(browser_request, business.id)
    if not credential:
        raise HTTPException(
            status_code=401,
            detail="Conversation authorization is required.",
        )
    session = find_active_session_by_credential(
        db,
        business_id=business.id,
        credential=credential,
    )
    if session is None or session.channel not in (WEBSITE_CHANNEL, WEB_CHANNEL):
        raise HTTPException(status_code=404, detail="Conversation session not found.")

    messages = db.scalars(
        select(ConversationMessage)
        .where(
            ConversationMessage.session_id == session.id,
            ConversationMessage.event_type.in_(
                ("user_message", "assistant_message")
            ),
        )
        .order_by(ConversationMessage.sequence_no)
    ).all()
    return ConversationHistoryResponse(
        messages=[
            {
                "sender": message.sender,
                "message": message.message,
                "sequence_no": message.sequence_no,
            }
            for message in messages
        ]
    )
