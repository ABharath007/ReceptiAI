"""Verify a business and assign its public chat slug as a trusted operator."""

import argparse

from app.database.database import SessionLocal
from app.services.business_identity_service import verify_business_for_public_chat


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Verify a business after independently confirming its identity and "
            "assign the public slug used by web chat."
        )
    )
    parser.add_argument("--business-id", type=int, required=True)
    parser.add_argument(
        "--slug",
        help="Optional verified public slug; defaults to the provisional business slug.",
    )
    args = parser.parse_args()

    db = SessionLocal()
    try:
        business = verify_business_for_public_chat(
            db,
            business_id=args.business_id,
            requested_slug=args.slug,
        )
        print(f"Business {business.id} verified with its approved public slug.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
