import re
from datetime import datetime, timezone
from datetime import time
import logging

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from langchain_core.tools import tool

from app.ai.context_manager import get_context

from app.ai.tool_results import (
    tool_success,
    tool_failure,
    serialize_resource,
    serialize_service,
    serialize_customer,
    serialize_appointment,
    serialize_ticket,
    serialize_knowledge,
)

from app.services.scheduling_service import get_available_slots, get_available_days
from app.services.date_interpretation import (
    resolve_business_date,
    resolve_date_range,
    business_today,
)
from app.services.booking_service import create_booking
from app.services.knowledge_service import search_knowledge
from app.services.service_service import get_service_by_name

from app.services.resource_service import (
    get_resources_by_service,
    get_services_by_resource,
    get_resource_by_name,
)

from app.services.customer_service import create_or_attach_verified_customer

from app.services.appointment_service import (
    get_customer_appointments,
    cancel_customer_appointment,
    reschedule_customer_appointment,
)

from app.services.ticket_service import (
    create_ticket,
    close_ticket as close_ticket_service,
    get_open_tickets,
)
from app.services.customer_verification_service import normalize_phone, verified_phone_digest


logger = logging.getLogger(__name__)


def _verified_customer(context) -> bool:
    if not (
        context.customer_verified
        and context.customer_id is not None
        and context.verified_phone_hash
        and context.session_id is not None
    ):
        return False
    from app.models.conversation_session import ConversationSession
    return context.db.query(ConversationSession.id).filter(
        ConversationSession.id == context.session_id,
        ConversationSession.business_id == context.business_id,
        ConversationSession.channel == context.channel,
        ConversationSession.customer_id == context.customer_id,
        ConversationSession.status == "active",
        ConversationSession.customer_verified_at.is_not(None),
        ConversationSession.verified_phone_hash == context.verified_phone_hash,
        ConversationSession.expires_at > datetime.now(timezone.utc),
    ).first() is not None


# ============================================================
# COMMON ERROR HANDLER
# ============================================================

def _handle_tool_error(context, exc: Exception):
    """
    Convert service/database exceptions into a safe structured
    response for the LLM.
    """

    if isinstance(exc, HTTPException):
        return tool_failure(
            message=str(exc.detail)
        )

    if isinstance(exc, SQLAlchemyError):
        if not context.operation_transaction_managed:
            context.db.rollback()

        logger.error("Database error while executing AI tool (%s)", type(exc).__name__)

        return tool_failure(
            message="A database error occurred while processing the request."
        )

    if not context.operation_transaction_managed:
        context.db.rollback()

    logger.error("Unexpected error while executing AI tool (%s)", type(exc).__name__)

    return tool_failure(
        message="An unexpected error occurred while processing the request."
    )


# ============================================================
# KNOWLEDGE
# ============================================================

@tool
def search_business_knowledge(query: str):
    """
    Search the current business knowledge base using a customer query.

    The business ID and database session come from the trusted
    agent context.
    """

    context = get_context()

    try:
        results = search_knowledge(
            db=context.db,
            business_id=context.business_id,
            query=query,
        )

        if not results:
            return tool_success(
                message="No relevant business information was found.",
                data={
                    "results": []
                },
            )

        return tool_success(
            message=f"Found {len(results)} relevant knowledge item(s).",
            data={
                "results": [
                    serialize_knowledge(item)
                    for item in results
                ]
            },
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


# ============================================================
# SCHEDULING
# ============================================================

@tool
def find_available_slots(
    resource_id: int,
    service_id: int,
    appointment_date: str,

):
    """
    Retrieve all available appointment start times for a resource
    on a specific date.

    The business context comes from the trusted agent context.
    """

    context = get_context()
    try:
        appointment_date = resolve_business_date(
            context.db, context.business_id, appointment_date
        )
    except (ValueError, HTTPException) as exc:
        message = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        return tool_failure(message=message)

    try:
        slots = get_available_slots(
            db=context.db,
            business_id=context.business_id,
            resource_id=resource_id,
            service_id=service_id,
            appointment_date=appointment_date,
        )

        if not slots:
            return tool_success(
                message=(
                    f"No available slots found for resource "
                    f"{resource_id} on {appointment_date}."
                ),
                data={
                    "resource_id": resource_id,
                    "service_id": service_id,
                    "appointment_date": str(appointment_date),
                    "weekday": appointment_date.strftime("%A"),
                    "available": False,
                    "slots": [],
                },
            )

        return tool_success(
            message=f"Available slots found for {appointment_date}.",
            data={
                "resource_id": resource_id,
                "service_id": service_id,
                "appointment_date": str(appointment_date),
                "weekday": appointment_date.strftime("%A"),
                "available": True,
                "slots": [
                    str(slot)
                    for slot in slots
                ],
            },
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)

@tool
def find_available_days(
    resource_id: int,
    service_id: int,
    date_request: str,
    preferred_time: str | None = None,
):
    """
    Find dates when a resource is available within a date range.

    If preferred_time is provided, only dates where that exact
    time is available are returned.
    """

    context = get_context()

    try:
        start_date, end_date, excluded_weekdays = resolve_date_range(
            date_request,
            today=business_today(context.db, context.business_id),
        )
        parsed_time = None

        if preferred_time is not None:
            try:
                parsed_time = parse_time_input(preferred_time)

            except ValueError as exc:
                return tool_failure(
                    message=str(exc),
                    data={
                        "preferred_time": preferred_time
                    }
                )

        available_days = get_available_days(
            db=context.db,
            business_id=context.business_id,
            resource_id=resource_id,
            service_id=service_id,
            start_date=start_date,
            end_date=end_date,
            preferred_time=parsed_time,
            excluded_weekdays=excluded_weekdays,
        )

        if not available_days:
            return tool_success(
                message="No available dates were found.",
                data={
                    "resource_id": resource_id,
                    "service_id": service_id,
                    "start_date": str(start_date),
                    "end_date": str(end_date),
                    "preferred_time": (
                        str(parsed_time)
                        if parsed_time
                        else None
                    ),
                    "available_days": [],
                },
            )

        return tool_success(
            message=(
                f"Found {len(available_days)} "
                f"available date(s)."
            ),
            data={
                "resource_id": resource_id,
                "service_id": service_id,
                "start_date": str(start_date),
                "end_date": str(end_date),
                "preferred_time": (
                    str(parsed_time)
                    if parsed_time
                    else None
                ),
                "available_days": available_days,
            },
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


# ============================================================
# BOOKING
# ============================================================

def parse_time_input(value: str) -> time:
    if not value or not value.strip():
        raise ValueError("Time cannot be empty.")

    text = value.strip().lower()

    # Normalize common expressions
    text = text.replace("’", "'")
    text = text.replace("o'clock", "")
    text = text.replace("oclock", "")
    text = text.replace("in the morning", "am")
    text = text.replace("in the afternoon", "pm")
    text = text.replace("in the evening", "pm")
    text = text.replace("in the night", "pm")

    text = re.sub(r"\s+", " ", text).strip()

    # 10 am / 10 pm
    match = re.fullmatch(r"(\d{1,2})\s*(am|pm)", text)

    if match:
        hour = int(match.group(1))
        period = match.group(2)

        if hour < 1 or hour > 12:
            raise ValueError("Invalid hour.")

        if period == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12

        return time(hour, 0)

    # 10:00 am / 10:00 pm
    # 10:00:00 am / 10:00:00 pm
    match = re.fullmatch(
        r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(am|pm)",
        text
    )

    if match:
        hour = int(match.group(1))
        minute = int(match.group(2))
        second = int(match.group(3) or 0)
        period = match.group(4)

        if hour < 1 or hour > 12:
            raise ValueError("Invalid hour.")

        if minute > 59 or second > 59:
            raise ValueError("Invalid minute or second.")

        if period == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12

        return time(hour, minute, second)

    # 10:00 / 10:00:00 / 9:30
    match = re.fullmatch(
        r"(\d{1,2}):(\d{2})(?::(\d{2}))?",
        text
    )

    if match:
        hour = int(match.group(1))
        minute = int(match.group(2))
        second = int(match.group(3) or 0)

        if hour > 23 or minute > 59 or second > 59:
            raise ValueError("Invalid time.")

        return time(hour, minute, second)

    # 10 / 9
    match = re.fullmatch(r"(\d{1,2})", text)

    if match:
        hour = int(match.group(1))

        if hour > 23:
            raise ValueError("Invalid hour.")

        return time(hour, 0)

    raise ValueError(
        "Invalid time format. Please provide a time such as 10 AM or 10:00."
    )


@tool
def book_appointment(
    resource_id: int,
    appointment_date: str,
    start_time: str,
    service_id: int,
    special_notes: str | None = None,
):
    """
    Book an appointment for the current customer.

    The business ID, customer ID, and database session come
    from the trusted agent context.
    """

    context = get_context()

    if not _verified_customer(context):
        return tool_failure(
            message="Customer verification is required for this operation."
        )

    try:
        appointment_date = resolve_business_date(
            context.db, context.business_id, appointment_date
        )
    except (ValueError, HTTPException) as exc:
        message = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        return tool_failure(message=message)
        
    try:
        parsed_start_time = parse_time_input(start_time)

    except ValueError as exc:
        return tool_failure(
            message=str(exc),
            data={
                "start_time": start_time
            }
        )

    try:
        appointment = create_booking(
            db=context.db,
            business_id=context.business_id,
            customer_id=context.customer_id,
            resource_id=resource_id,
            service_id=service_id,
            appointment_date=appointment_date,
            start_time=parsed_start_time,
            special_notes=special_notes,
            commit=not context.operation_transaction_managed,
        )

        return tool_success(
            message="Appointment booked successfully.",
            data=serialize_appointment(appointment),
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


# ============================================================
# RESOURCE / SERVICE
# ============================================================

@tool
def find_resources_by_service(
    service_id: int,
):
    """
    Find resources that provide a specific service.
    """

    context = get_context()

    try:
        resources = get_resources_by_service(
            db=context.db,
            business_id=context.business_id,
            service_id=service_id,
        )

        if not resources:
            return tool_success(
                message=f"No resources found for service {service_id}.",
                data={
                    "service_id": service_id,
                    "resources": [],
                },
            )

        return tool_success(
            message=f"Found {len(resources)} resource(s).",
            data={
                "service_id": service_id,
                "resources": [
                    serialize_resource(resource)
                    for resource in resources
                ],
            },
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


@tool
def find_services_by_resource(
    resource_id: int,
):
    """
    Find services provided by a specific resource.
    """

    context = get_context()

    try:
        services = get_services_by_resource(
            db=context.db,
            business_id=context.business_id,
            resource_id=resource_id,
        )

        if not services:
            return tool_success(
                message=f"No services found for resource {resource_id}.",
                data={
                    "resource_id": resource_id,
                    "services": [],
                },
            )

        return tool_success(
            message=f"Found {len(services)} service(s).",
            data={
                "resource_id": resource_id,
                "services": [
                    serialize_service(service)
                    for service in services
                ],
            },
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


@tool
def find_resource_by_name(
    resource_name: str,
):
    """
    Find a resource such as a doctor, stylist, therapist,
    or staff member by name for the current business.

    The business ID and database session come from the
    trusted agent context.
    """

    context = get_context()

    try:
        resource = get_resource_by_name(
            db=context.db,
            business_id=context.business_id,
            resource_name=resource_name,
        )

        return tool_success(
            message=f"Resource '{resource_name}' found.",
            data=serialize_resource(resource),
        )

    except Exception as exc:
        if isinstance(exc, HTTPException) and exc.status_code == 404:
            return tool_failure(
                message=f"No resource named '{resource_name}' was found.",
                data=None,
            )

        return _handle_tool_error(context, exc)

@tool
def find_service_by_name(
    service_name: str,
):
    """
    Find an active service by name for the current business.
    """

    context = get_context()

    try:
        service = get_service_by_name(
            db=context.db,
            business_id=context.business_id,
            service_name=service_name,
        )

        return tool_success(
            message=f"Service '{service_name}' found.",
            data=serialize_service(service),
        )

    except Exception as exc:
        if isinstance(exc, HTTPException) and exc.status_code == 404:
            return tool_failure(
                message=f"No service named '{service_name}' was found.",
                data=None,
            )

        return _handle_tool_error(context, exc)

# ============================================================
# CUSTOMER
# ============================================================

@tool
def find_customer_by_phone(
    phone: str,
):
    """
    Phone lookup is not proof of identity. This public tool is intentionally
    non-enumerating; customer identity is established only by OTP verification.
    """

    context = get_context()

    return tool_failure(message="Customer verification is required.")


@tool
def create_customer(
    name: str,
    phone: str,
    email: str | None = None,
):
    """
    Create a customer for the current business if the customer
    does not already exist.
    """

    context = get_context()

    try:
        normalized_phone = normalize_phone(phone)
        expected_phone_hash = verified_phone_digest(
            context.business_id,
            context.channel,
            phone,
        )
    except HTTPException as exc:
        return tool_failure(message=str(exc.detail))
    if not context.customer_verified or context.session_id is None or context.verified_phone_hash != expected_phone_hash:
        return tool_failure(message="Customer verification is required before customer details can be saved.")

    try:
        customer = create_or_attach_verified_customer(
            db=context.db,
            business_id=context.business_id,
            session_id=context.session_id,
            name=name,
            phone=normalized_phone,
            email=email,
            verified_phone_hash=context.verified_phone_hash,
            commit=not context.operation_transaction_managed,
        )

        context.customer_id = customer.id
        context.customer_phone = normalized_phone

        return tool_success(
            message="Customer profile is ready for the requested operation.",
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)

# ============================================================
# APPOINTMENTS
# ============================================================

@tool
def list_my_appointments():
    """
    List appointments belonging to the current customer.
    """

    context = get_context()

    if not _verified_customer(context):
        return tool_failure(
            message="Customer verification is required for this operation."
        )

    try:
        appointments = get_customer_appointments(
            db=context.db,
            business_id=context.business_id,
            customer_id=context.customer_id,
        )

        if not appointments:
            return tool_success(
                message="No appointments were found.",
                data={
                    "appointments": []
                },
            )

        return tool_success(
            message=f"Found {len(appointments)} appointment(s).",
            data={
                "appointments": [
                    serialize_appointment(appointment)
                    for appointment in appointments
                ]
            },
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


@tool
def cancel_my_appointment(
    appointment_id: int,
):
    """
    Cancel an appointment belonging to the current customer.
    """

    context = get_context()

    if not _verified_customer(context):
        return tool_failure(
            message="Customer verification is required for this operation."
        )

    try:
        appointment = cancel_customer_appointment(
            db=context.db,
            business_id=context.business_id,
            customer_id=context.customer_id,
            appointment_id=appointment_id,
            commit=not context.operation_transaction_managed,
        )

        return tool_success(
            message="Appointment cancelled successfully.",
            data=serialize_appointment(appointment),
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


@tool
def reschedule_my_appointment(
    appointment_id: int,
    new_date: str,
    new_start_time: str,
):
    """
    Reschedule an appointment belonging to the current customer.

    The new start time may be provided in formats such as:
    10 AM, 10:00 AM, 10:00, or 14:30.
    """

    context = get_context()

    if not _verified_customer(context):
        return tool_failure(
            message="Customer verification is required for this operation."
        )

    try:
        new_date = resolve_business_date(
            context.db, context.business_id, new_date
        )
    except (ValueError, HTTPException) as exc:
        message = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        return tool_failure(message=message)

    try:
        parsed_start_time = parse_time_input(
            new_start_time
        )

    except ValueError as exc:
        return tool_failure(
            message=str(exc),
            data={
                "new_start_time": new_start_time
            }
        )

    try:
        appointment = reschedule_customer_appointment(
            db=context.db,
            business_id=context.business_id,
            customer_id=context.customer_id,
            appointment_id=appointment_id,
            new_date=new_date,
            new_start_time=parsed_start_time,
            commit=not context.operation_transaction_managed,
        )

        return tool_success(
            message="Appointment rescheduled successfully.",
            data=serialize_appointment(appointment),
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


# ============================================================
# TICKETS
# ============================================================

@tool
def raise_ticket(
    subject: str,
    description: str,
    appointment_id: int | None = None,
    priority: str = "MEDIUM",
):
    """
    Create a support ticket for the current customer.

    The business ID, customer ID, and database session come
    from the trusted agent context.
    """

    context = get_context()

    if not _verified_customer(context):
        return tool_failure(
            message="Customer verification is required for this operation."
        )

    try:
        ticket = create_ticket(
            db=context.db,
            business_id=context.business_id,
            customer_id=context.customer_id,
            subject=subject,
            description=description,
            appointment_id=appointment_id,
            priority=priority,
            commit=not context.operation_transaction_managed,
        )

        return tool_success(
            message="Support ticket created successfully.",
            data=serialize_ticket(ticket),
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


@tool
def close_ticket(
    ticket_id: int,
):
    """
    Close a ticket belonging to the current business.
    """

    context = get_context()

    try:
        ticket = close_ticket_service(
            db=context.db,
            business_id=context.business_id,
            ticket_id=ticket_id,
        )

        return tool_success(
            message="Ticket closed successfully.",
            data=serialize_ticket(ticket),
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)


@tool
def list_open_tickets():
    """
    Get all open tickets for the current business.
    """

    context = get_context()

    try:
        tickets = get_open_tickets(
            db=context.db,
            business_id=context.business_id,
        )

        if not tickets:
            return tool_success(
                message="There are no open tickets.",
                data={
                    "tickets": []
                },
            )

        return tool_success(
            message=f"Found {len(tickets)} open ticket(s).",
            data={
                "tickets": [
                    serialize_ticket(ticket)
                    for ticket in tickets
                ]
            },
        )

    except Exception as exc:
        return _handle_tool_error(context, exc)
