from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import InvalidTokenError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.tokens import decode_access_token
from app.database.database import get_db
from app.models.business import Business
from app.models.business_membership import BusinessMembership
from app.models.user import User


bearer_scheme = HTTPBearer(auto_error=False)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        user_id = decode_access_token(credentials.credentials)
    except InvalidTokenError as exc:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired access token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    user = db.scalar(select(User).where(User.id == user_id))
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(status_code=403, detail="This account is disabled.")
    return user


def require_business_membership(
    business_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Business:
    assert_business_access(db, user_id=current_user.id, business_id=business_id)
    business = db.scalar(select(Business).where(Business.id == business_id))
    if business is None:
        # An orphaned membership should not grant access.
        raise HTTPException(status_code=403, detail="You do not have access to this business.")
    return business


def get_user_business_ids(db: Session, user_id: int) -> list[int]:
    return list(
        db.scalars(
            select(BusinessMembership.business_id).where(
                BusinessMembership.user_id == user_id
            )
        ).all()
    )


def assert_business_access(db: Session, *, user_id: int, business_id: int) -> None:
    membership = db.scalar(
        select(BusinessMembership).where(
            BusinessMembership.business_id == business_id,
            BusinessMembership.user_id == user_id,
        )
    )
    if membership is None:
        raise HTTPException(
            status_code=403,
            detail="You do not have access to this business.",
        )
