from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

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
from app.services.conversation_service import resume_conversation_session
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


def _authorized_session(db: Session, business_slug: str, authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Conversation authorization is required.")
    business = resolve_public_business(db, business_slug)
    credential = authorization[7:].strip()
    if not credential:
        raise HTTPException(status_code=401, detail="Conversation authorization is required.")
    session = resume_conversation_session(
        db,
        business_id=business.id,
        channel="web",
        credential=credential,
    )
    return business, session


@router.post("/otp", response_model=OtpStatusResponse)
def request_otp(
    business_slug: str,
    request: OtpRequest,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    business, session = _authorized_session(db, business_slug, authorization)
    message = request_customer_otp(
        db,
        business_id=business.id,
        session_id=session.id,
        channel="web",
        phone=request.phone,
    )
    return OtpStatusResponse(message=message or GENERIC_OTP_MESSAGE)


@router.post("/verify", response_model=OtpStatusResponse)
def verify_otp(
    business_slug: str,
    request: OtpVerifyRequest,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    business, session = _authorized_session(db, business_slug, authorization)
    verify_customer_otp(
        db,
        business_id=business.id,
        session_id=session.id,
        channel="web",
        phone=request.phone,
        code=request.code,
    )
    return OtpStatusResponse(message="Customer verification completed.")


@router.post("/widget/request", response_model=WidgetVerificationStartResponse)
def request_widget_verification(
    business_slug: str,
    request: OtpRequest,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    business, session = _authorized_session(db, business_slug, authorization)
    transaction_id, expires_at = start_widget_verification(
        db,
        business_id=business.id,
        session_id=session.id,
        channel="web",
        phone=request.phone,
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
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    business, session = _authorized_session(db, business_slug, authorization)
    complete_widget_verification(
        db,
        business_id=business.id,
        session_id=session.id,
        channel="web",
        transaction_id=request.transaction_id,
        access_token=request.access_token,
    )
    return WidgetVerificationCompleteResponse(
        message="Customer verification completed."
    )
