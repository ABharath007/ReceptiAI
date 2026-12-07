import argparse

from sqlalchemy import select

from app.database.database import SessionLocal
from app.models.user import User
from app.services.auth_service import normalize_email
from app.services.business_membership_service import add_business_member


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Link an existing ReceptiAI user to a business."
    )
    parser.add_argument("--business-id", type=int, required=True)
    parser.add_argument("--email", required=True)
    args = parser.parse_args()

    db = SessionLocal()
    try:
        user = db.scalar(
            select(User).where(User.email == normalize_email(args.email))
        )
        if user is None:
            parser.error("No registered user has that email.")
        add_business_member(db, business_id=args.business_id, user_id=user.id)
        print("Business membership is ready.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
