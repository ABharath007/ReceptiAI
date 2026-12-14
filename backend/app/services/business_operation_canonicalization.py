import hashlib
from datetime import date, datetime, time, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.appointment import Appointment
from app.models.service import Service
from app.services.customer_verification_service import normalize_phone
from app.services.date_interpretation import resolve_business_date
from app.services.time_parsing import parse_time_input


CANONICAL_OPERATION_VERSION = 1
CANONICAL_TOOLS = {
    "book_appointment",
    "create_customer",
    "cancel_my_appointment",
    "reschedule_my_appointment",
    "raise_ticket",
    "close_ticket",
}


def _sha256_text(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Expected a text value.")
    return hashlib.sha256(value.strip().encode("utf-8")).hexdigest()


def _positive_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _optional_positive_int(value) -> int | None:
    if value is None:
        return None
    return _positive_int(value)


def _resolve_date(db: Session, business_id: int, value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        resolved = resolve_business_date(db, business_id, value)
    except (ValueError, HTTPException):
        return None
    return resolved.isoformat()


def _parse_time(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_time_input(value).isoformat()
    except ValueError:
        return None


def _service_duration(db: Session, business_id: int, service_id: int):
    return db.scalar(
        select(Service.duration_minutes).where(
            Service.id == service_id,
            Service.business_id == business_id,
            Service.is_active.is_(True),
        )
    )


def _end_time(start: time, duration_minutes: int) -> str | None:
    if duration_minutes <= 0:
        return None
    start_datetime = datetime.combine(date.min, start)
    end_datetime = start_datetime + timedelta(minutes=duration_minutes)
    return end_datetime.time().isoformat()


def _appointment_duration(appointment: Appointment):
    start = datetime.combine(appointment.appointment_date, appointment.start_time)
    end = datetime.combine(appointment.appointment_date, appointment.end_time)
    duration = end - start
    if duration.total_seconds() <= 0:
        return None
    return int(duration.total_seconds() // 60)


def _scope(business_id: int, session_id: int) -> dict:
    return {"business_id": business_id, "session_id": session_id}


def _result(
    *,
    business_id: int,
    session_id: int,
    fingerprint_args: dict,
    request_args: dict,
    expected: dict | None = None,
) -> dict:
    scope = _scope(business_id, session_id)
    return {
        "version": CANONICAL_OPERATION_VERSION,
        "scope": scope,
        "fingerprint": {"scope": scope, "args": fingerprint_args},
        "request": {
            "scope": scope,
            "args": request_args,
            "expected": expected or {},
        },
    }


def _book_appointment(db: Session, *, business_id: int, session_id: int, arguments: dict):
    resource_id = _positive_int(arguments.get("resource_id"))
    service_id = _positive_int(arguments.get("service_id"))
    appointment_date = _resolve_date(db, business_id, arguments.get("appointment_date"))
    start_time = _parse_time(arguments.get("start_time"))
    if not all([resource_id, service_id, appointment_date, start_time]):
        return None

    duration_minutes = _service_duration(db, business_id, service_id)
    if duration_minutes is None:
        return None
    end_time = _end_time(time.fromisoformat(start_time), duration_minutes)
    if end_time is None:
        return None

    special_notes = arguments.get("special_notes")
    if special_notes is not None and not isinstance(special_notes, str):
        return None
    notes_hash = _sha256_text(special_notes)

    fingerprint_args = {
        "resource_id": resource_id,
        "service_id": service_id,
        "appointment_date": appointment_date,
        "start_time": start_time,
        "special_notes_sha256": notes_hash,
    }
    request_args = dict(fingerprint_args)
    return _result(
        business_id=business_id,
        session_id=session_id,
        fingerprint_args=fingerprint_args,
        request_args=request_args,
        expected={"end_time": end_time},
    )


def _create_customer(*, business_id: int, session_id: int, arguments: dict):
    try:
        phone_hash = _sha256_text(normalize_phone(arguments.get("phone")))
    except (HTTPException, ValueError, TypeError):
        return None

    name = arguments.get("name")
    email = arguments.get("email")
    if not isinstance(name, str) or not name.strip():
        return None
    if email is not None and not isinstance(email, str):
        return None

    return _result(
        business_id=business_id,
        session_id=session_id,
        fingerprint_args={"phone_sha256": phone_hash},
        request_args={
            "phone_sha256": phone_hash,
            "name_sha256": _sha256_text(name),
            "email_sha256": _sha256_text(email.strip().lower() if email else None),
        },
    )


def _appointment_id(arguments: dict) -> int | None:
    return _positive_int(arguments.get("appointment_id"))


def _cancel_my_appointment(*, business_id: int, session_id: int, arguments: dict):
    appointment_id = _appointment_id(arguments)
    if appointment_id is None:
        return None
    args = {"appointment_id": appointment_id}
    return _result(
        business_id=business_id,
        session_id=session_id,
        fingerprint_args=args,
        request_args=args,
        expected={"status": "CANCELLED"},
    )


def _reschedule_my_appointment(db: Session, *, business_id: int, session_id: int, arguments: dict):
    appointment_id = _appointment_id(arguments)
    new_date = _resolve_date(db, business_id, arguments.get("new_date"))
    new_start_time = _parse_time(arguments.get("new_start_time"))
    if appointment_id is None or not new_date or not new_start_time:
        return None

    appointment = db.scalar(
        select(Appointment).where(
            Appointment.id == appointment_id,
            Appointment.business_id == business_id,
        )
    )
    if appointment is None or appointment.status != "BOOKED":
        return None
    duration_minutes = _appointment_duration(appointment)
    if duration_minutes is None:
        return None

    start = time.fromisoformat(new_start_time)
    end_time = _end_time(start, duration_minutes)
    if end_time is None:
        return None

    fingerprint_args = {
        "appointment_id": appointment_id,
        "new_date": new_date,
        "new_start_time": new_start_time,
    }
    return _result(
        business_id=business_id,
        session_id=session_id,
        fingerprint_args=fingerprint_args,
        request_args=fingerprint_args,
        expected={"new_end_time": end_time},
    )


def _normalized_ticket_priority(value) -> str | None:
    if value is None:
        return "MEDIUM"
    if not isinstance(value, str):
        return None
    normalized = value.strip().upper()
    return normalized or "MEDIUM"


def _raise_ticket(*, business_id: int, session_id: int, arguments: dict):
    subject = arguments.get("subject")
    description = arguments.get("description")
    if not isinstance(subject, str) or not subject.strip():
        return None
    if not isinstance(description, str) or not description.strip():
        return None

    appointment_id = _optional_positive_int(arguments.get("appointment_id"))
    if arguments.get("appointment_id") is not None and appointment_id is None:
        return None
    priority = _normalized_ticket_priority(arguments.get("priority", "MEDIUM"))
    if priority is None:
        return None

    args = {
        "appointment_id": appointment_id,
        "priority": priority,
        "subject_sha256": _sha256_text(subject),
        "description_sha256": _sha256_text(description),
    }
    return _result(
        business_id=business_id,
        session_id=session_id,
        fingerprint_args=args,
        request_args=args,
        expected={"status": "OPEN"},
    )


def _close_ticket(*, business_id: int, session_id: int, arguments: dict):
    ticket_id = _positive_int(arguments.get("ticket_id"))
    if ticket_id is None:
        return None
    args = {"ticket_id": ticket_id}
    return _result(
        business_id=business_id,
        session_id=session_id,
        fingerprint_args=args,
        request_args=args,
        expected={"status": "CLOSED"},
    )


_CANONICALIZERS = {
    "book_appointment": _book_appointment,
    "create_customer": _create_customer,
    "cancel_my_appointment": _cancel_my_appointment,
    "reschedule_my_appointment": _reschedule_my_appointment,
    "raise_ticket": _raise_ticket,
    "close_ticket": _close_ticket,
}


def canonicalize_business_operation(
    db: Session,
    *,
    business_id: int,
    session_id: int,
    tool_name: str,
    arguments: dict,
) -> dict | None:
    if tool_name not in CANONICAL_TOOLS or not isinstance(arguments, dict):
        return None
    canonicalizer = _CANONICALIZERS.get(tool_name)
    if canonicalizer is None:
        return None
    try:
        if tool_name in {"book_appointment", "reschedule_my_appointment"}:
            return canonicalizer(
                db,
                business_id=business_id,
                session_id=session_id,
                arguments=arguments,
            )
        return canonicalizer(
            business_id=business_id,
            session_id=session_id,
            arguments=arguments,
        )
    except (HTTPException, ValueError, TypeError):
        return None
