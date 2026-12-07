import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.business_settings import BusinessSettings


WEEKDAY_NUMBERS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


def get_business_timezone(db: Session, business_id: int) -> ZoneInfo:
    settings = (
        db.query(BusinessSettings)
        .filter(BusinessSettings.business_id == business_id)
        .first()
    )
    timezone_name = settings.timezone if settings else "Asia/Kolkata"
    try:
        return ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Invalid business timezone configured: {timezone_name}",
        ) from exc


def business_today(db: Session, business_id: int, now: datetime | None = None) -> date:
    timezone = get_business_timezone(db, business_id)
    instant = now or datetime.now(timezone)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone)
    return instant.astimezone(timezone).date()


def _parse_explicit_date(value: str, reference_year: int) -> date:
    value = value.strip()
    try:
        return date.fromisoformat(value)
    except ValueError:
        pass

    for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %d", "%b %d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            parsed = datetime.strptime(value, fmt).date()
            return parsed.replace(year=reference_year) if "%Y" not in fmt and "%y" not in fmt else parsed
        except ValueError:
            continue
    raise ValueError(f"Could not understand date '{value}'. Use an explicit date or a supported relative range.")


def resolve_date_range(
    request: str,
    *,
    today: date,
) -> tuple[date, date, list[int]]:
    """Resolve supported date phrases against the business-local date."""
    if not request or not request.strip():
        raise ValueError("A date or date range is required.")

    text = request.strip().lower()
    excluded: list[int] = []
    exclusion = re.search(r"\bexcept\s+(.+)$", text)
    if exclusion:
        for raw_day in re.split(r"\s*(?:,|and)\s*", exclusion.group(1)):
            day = raw_day.strip().rstrip("s")
            if day not in WEEKDAY_NUMBERS:
                raise ValueError(f"Unsupported excluded weekday: {raw_day.strip()}.")
            excluded.append(WEEKDAY_NUMBERS[day])
        text = text[:exclusion.start()].strip()

    if text in {"today", "tomorrow"}:
        start = today + timedelta(days=text == "tomorrow")
        return start, start, excluded

    if text in {"this week", "current week"}:
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=6), excluded

    if text in {"next week", "following week"}:
        start = today - timedelta(days=today.weekday()) + timedelta(days=7)
        return start, start + timedelta(days=6), excluded

    # Explicit ranges accept ISO dates, e.g. 2026-12-10 to 2026-12-14.
    text = re.sub(r"^(?:between|from)\s+", "", text)
    parts = re.split(r"\s+(?:to|through|until|and|-)\s+", text, maxsplit=1)
    if len(parts) == 2:
        start = _parse_explicit_date(parts[0], today.year)
        end = _parse_explicit_date(parts[1], start.year)
        return start, end, excluded

    single = _parse_explicit_date(text, today.year)
    return single, single, excluded


def resolve_business_date(db: Session, business_id: int, request: str) -> date:
    today = business_today(db, business_id)
    start, end, _ = resolve_date_range(request, today=today)
    if start != end:
        raise ValueError("Please provide one date for this action, not a date range.")
    return start
