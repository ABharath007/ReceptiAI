from fastapi import APIRouter, Depends, HTTPException, Request, Response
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
from app.schemas.chat import (
    ChatRequest,
    ChatResponse,
)
from app.services.business_identity_service import resolve_public_business
from app.services.conversation_service import (
    WEBSITE_CHANNEL,
    WEB_CHANNEL,
    create_conversation_session,
    resume_conversation_session,
)
from app.services.conversation_orchestrator import orchestrate_conversation


router = APIRouter(prefix="/chat", tags=["AI Chat"])


@router.post("/", response_model=ChatResponse)
def chat(
    request: ChatRequest,
    browser_request: Request,
    response: Response,
    db: Session = Depends(get_db)
):
    require_allowed_browser_origin(browser_request)
    business = resolve_public_business(db, request.business_slug)
    identity = get_browser_identity(browser_request) or new_browser_identity()

    settings = get_conversation_settings()
    credential = get_session_credential(browser_request, business.id)
    session = None
    if credential:
        require_csrf_token(
            browser_request,
            business_id=business.id,
            credential=credential,
        )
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
        session, credential = create_conversation_session(
            db,
            business.id,
            expires_in=settings.session_ttl,
            channel=WEBSITE_CHANNEL,
            channel_identity=identity,
        )

    if credential is None:
        raise HTTPException(
            status_code=500,
            detail="Conversation session credentials are unavailable.",
        )

    result = orchestrate_conversation(
        db,
        business_id=business.id,
        channel=session.channel,
        session=session,
        message=request.message,
    )
    set_session_cookies(
        response,
        business_id=business.id,
        identity=identity,
        credential=credential,
    )

    return ChatResponse(response=result.response)
