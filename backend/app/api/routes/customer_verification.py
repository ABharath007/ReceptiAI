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
from app.database.database import get_db
from app.schemas.customer_verification import (
    OtpRequest,
    OtpStatusResponse,
    OtpVerifyRequest,
    WidgetVerificationCompleteRequest,
    WidgetVerificationCompleteResponse,
    WidgetVerificationStartResponse,
)
from app.services.business_identity_service import resolve_public_business
from app.services.conversation_service import (
    WEBSITE_CHANNEL,
    WEB_CHANNEL,
    resume_conversation_session,
)
from app.services.customer_verification_service import (
    GENERIC_OTP_MESSAGE,
    request_customer_otp,
    verify_customer_otp,
)
from app.services.customer_verification_widget_service import (
    complete_widget_verification,
    start_widget_verification,
)


router = APIRouter(prefix="/public/businesses/{business_slug}/customer-verification", tags=["Customer Verification"])


def _authorized_session(db: Session, business_slug: str, request: Request):
    require_allowed_browser_origin(request)
    business = resolve_public_business(db, business_slug)
    credential = get_session_credential(request, business.id)
    if not credential:
        raise HTTPException(status_code=401, detail="Conversation authorization is required.")
    require_csrf_token(
        request,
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
            )
            identity = get_browser_identity(request) or new_browser_identity()
            return business, session, identity, credential
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
    raise HTTPException(status_code=404, detail="Conversation session not found.")


@router.post("/otp", response_model=OtpStatusResponse)
def request_otp(
    business_slug: str,
    request: OtpRequest,
    browser_request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    business, session, identity, credential = _authorized_session(
        db, business_slug, browser_request
    )
    message = request_customer_otp(
        db,
        business_id=business.id,
        session_id=session.id,
        channel=session.channel,
        phone=request.phone,
    )
    set_session_cookies(
        response,
        business_id=business.id,
        identity=identity,
        credential=credential,
    )
    return OtpStatusResponse(message=message or GENERIC_OTP_MESSAGE)


@router.post("/verify", response_model=OtpStatusResponse)
def verify_otp(
    business_slug: str,
    request: OtpVerifyRequest,
    browser_request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    business, session, identity, credential = _authorized_session(
        db, business_slug, browser_request
    )
    verify_customer_otp(
        db,
        business_id=business.id,
        session_id=session.id,
        channel=session.channel,
        phone=request.phone,
        code=request.code,
    )
    set_session_cookies(
        response,
        business_id=business.id,
        identity=identity,
        credential=credential,
    )
    return OtpStatusResponse(message="Customer verification completed.")


@router.post("/widget/request", response_model=WidgetVerificationStartResponse)
def request_widget_verification(
    business_slug: str,
    request: OtpRequest,
    browser_request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    business, session, identity, credential = _authorized_session(
        db, business_slug, browser_request
    )
    transaction_id, expires_at = start_widget_verification(
        db,
        business_id=business.id,
        session_id=session.id,
        channel=session.channel,
        phone=request.phone,
    )
    set_session_cookies(
        response,
        business_id=business.id,
        identity=identity,
        credential=credential,
    )
    return WidgetVerificationStartResponse(
        transaction_id=transaction_id,
        expires_at=expires_at,
        message="Continue verification in the MSG91 Widget.",
    )


@router.post("/widget/verify", response_model=WidgetVerificationCompleteResponse)
def verify_widget_access_token(
    business_slug: str,
    request: WidgetVerificationCompleteRequest,
    browser_request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    business, session, identity, credential = _authorized_session(
        db, business_slug, browser_request
    )
    complete_widget_verification(
        db,
        business_id=business.id,
        session_id=session.id,
        channel=session.channel,
        transaction_id=request.transaction_id,
        access_token=request.access_token,
    )
    set_session_cookies(
        response,
        business_id=business.id,
        identity=identity,
        credential=credential,
    )
    return WidgetVerificationCompleteResponse(
        message="Customer verification completed."
    )
