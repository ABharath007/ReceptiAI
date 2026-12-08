from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from app.database.database import get_db
from app.schemas.customer_verification import OtpRequest, OtpStatusResponse, OtpVerifyRequest
from app.services.business_identity_service import resolve_public_business
from app.services.conversation_service import resume_conversation_session
from app.services.customer_verification_service import (
    GENERIC_OTP_MESSAGE,
    request_customer_otp,
    verify_customer_otp,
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
