from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.auth.tokens import create_access_token
from app.database.database import get_db
from app.models.user import User
from app.schemas.auth import (
    AccessTokenResponse,
    AuthenticatedUserResponse,
    LoginRequest,
    RegisterRequest,
)
from app.services.auth_service import authenticate_user, register_user


router = APIRouter(prefix="/auth", tags=["Authentication"])


@router.post(
    "/register",
    response_model=AuthenticatedUserResponse,
    status_code=status.HTTP_201_CREATED,
)
def register(
    request: RegisterRequest,
    db: Session = Depends(get_db),
):
    return register_user(db, email=str(request.email), password=request.password)


@router.post("/token", response_model=AccessTokenResponse)
def login(
    request: LoginRequest,
    db: Session = Depends(get_db),
):
    user = authenticate_user(
        db,
        email=str(request.email),
        password=request.password,
    )
    token, expires_in = create_access_token(user.id)
    return AccessTokenResponse(access_token=token, expires_in=expires_in)


@router.get("/me", response_model=AuthenticatedUserResponse)
def get_me(current_user: User = Depends(get_current_user)):
    return current_user
