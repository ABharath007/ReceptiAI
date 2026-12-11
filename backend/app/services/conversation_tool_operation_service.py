import hashlib
import json
import logging
import re
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from fastapi import HTTPException
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.ai.context_manager import get_context, reset_context, set_context
from app.models.appointment import Appointment
from app.models.customer import Customer
from app.models.conversation_message import ConversationMessage
from app.models.conversation_session import ConversationSession
from app.models.ticket import Ticket
from app.models.conversation_tool_operation import ConversationToolOperation
from app.models.conversation_turn import ConversationTurn
from app.services.conversation_service import append_conversation_event_in_transaction
from app.services.conversation_turn_service import (
    ConversationTurnClaim,
    _database_now,
    _lock_session_and_turn,
)


logger = logging.getLogger(__name__)
_SAFE_ARGUMENT_FIELDS = {
    "search_business_knowledge": set(),
    "find_available_slots": {"resource_id", "service_id"},
    "find_available_days": {"resource_id", "service_id"},
    "book_appointment": {"resource_id", "service_id"},
    "find_resources_by_service": {"service_id"},
    "find_services_by_resource": {"resource_id"},
    "find_resource_by_name": set(),
    "find_service_by_name": set(),
    "find_customer_by_phone": set(),
    "create_customer": set(),
    "list_my_appointments": set(),
    "cancel_my_appointment": {"appointment_id"},
    "reschedule_my_appointment": {"appointment_id"},
    "raise_ticket": {"appointment_id", "priority"},
    "close_ticket": {"ticket_id"},
}
_ENTITY_TYPES = {
    "book_appointment": "appointment",
    "cancel_my_appointment": "appointment",
    "reschedule_my_appointment": "appointment",
    "create_customer": "customer",
    "raise_ticket": "ticket",
}
_RECONCILABLE_ENTITIES = {
    ("book_appointment", "appointment"): Appointment,
    ("create_customer", "customer"): Customer,
    ("raise_ticket", "ticket"): Ticket,
}
_SAFE_ERROR_CODE = re.compile(r"[a-z0-9_]{1,64}\Z")


class _ToolExecutionFailed(Exception):
    def __init__(self, result: ToolMessage) -> None:
        self.result = result



def _lock_and_validate_ownership(
    db: Session,
    claim: ConversationTurnClaim,
) -> tuple[ConversationSession, ConversationTurn, datetime]:
    active_session, turn = _lock_session_and_turn(db, claim)
    now = _database_now(db)
    lease_expires = turn.lease_expires_at
    if lease_expires is not None and lease_expires.tzinfo is None:
        lease_expires = lease_expires.replace(tzinfo=timezone.utc)
    session_expires = active_session.expires_at
    if session_expires is not None and session_expires.tzinfo is None:
        session_expires = session_expires.replace(tzinfo=timezone.utc)

    if (
        active_session.status != "active"
        or session_expires is None
        or session_expires <= now
        or turn.status != "running"
        or turn.fencing_token != claim.fencing_token
        or lease_expires is None
        or lease_expires <= now
    ):
        raise HTTPException(status_code=409, detail="Turn ownership is no longer valid.")
    return active_session, turn, now


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Tool arguments are not valid JSON.") from exc


def _redact_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    safe_fields = _SAFE_ARGUMENT_FIELDS.get(tool_name)
    if safe_fields is None:
        return {}

    safe_arguments = {}
    for key, value in arguments.items():
        normalized_key = key.casefold()
        if normalized_key not in safe_fields:
            continue
        if normalized_key.endswith("_id") and type(value) is int and value > 0:
            safe_arguments[key] = value
        elif (
            normalized_key == "priority"
            and isinstance(value, str)
            and value.upper() in {"LOW", "MEDIUM", "HIGH"}
        ):
            safe_arguments[key] = value.upper()
    return safe_arguments


def _tool_calls(message: AIMessage) -> list[dict[str, Any]]:
    calls = message.tool_calls
    if not isinstance(calls, list) or not calls:
        return []
    normalized = []
    for call in calls:
        if not isinstance(call, dict):
            raise HTTPException(status_code=422, detail="Malformed AI tool call.")
        name = call.get("name")
        arguments = call.get("args")
        call_id = call.get("id")
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            raise HTTPException(status_code=422, detail="Malformed AI tool call.")
        if not isinstance(call_id, str) or not call_id or len(call_id) > 255:
            raise HTTPException(status_code=422, detail="AI tool call has no valid ID.")
        normalized.append(
            {
                "id": call_id,
                "name": name,
                "args": arguments,
                "type": "tool_call",
            }
        )
    if len({call["id"] for call in normalized}) != len(normalized):
        raise HTTPException(status_code=422, detail="AI tool call IDs must be unique.")
    return normalized


def persist_tool_call_batch(
    db: Session,
    claim: ConversationTurnClaim,
    message: AIMessage,
) -> None:
    calls = _tool_calls(message)
    if not calls:
        return
    try:
        with db.begin():
            active_session, _, _ = _lock_and_validate_ownership(db, claim)
            operation_refs = []
            for call in calls:
                argument_hash = hashlib.sha256(
                    _canonical_json(call["args"]).encode("utf-8")
                ).hexdigest()
                existing = db.scalar(
                    select(ConversationToolOperation)
                    .where(
                        ConversationToolOperation.turn_id == claim.turn_id,
                        ConversationToolOperation.tool_call_id == call["id"],
                    )
                    .with_for_update()
                )
                operation_key = hashlib.sha256(
                    f"{call['name']}\0{argument_hash}".encode("utf-8")
                ).hexdigest()
                if existing is None:
                    existing = db.scalar(
                        select(ConversationToolOperation)
                        .where(
                            ConversationToolOperation.turn_id == claim.turn_id,
                            ConversationToolOperation.operation_key == operation_key,
                        )
                        .with_for_update()
                    )
                if existing is not None:
                    if (
                        existing.tool_name != call["name"]
                        or existing.argument_hash != argument_hash
                    ):
                        raise HTTPException(
                            status_code=409,
                            detail="A tool-call ID was reused with different content.",
                        )
                    operation_refs.append(
                        {"tool_call_id": call["id"], "operation_id": existing.id}
                    )
                    continue

                operation_id = str(uuid4())
                db.add(
                    ConversationToolOperation(
                        id=operation_id,
                        business_id=claim.business_id,
                        session_id=claim.session_id,
                        turn_id=claim.turn_id,
                        operation_key=operation_key,
                        tool_call_id=call["id"],
                        tool_name=call["name"],
                        argument_hash=argument_hash,
                        claim_fencing_token=claim.fencing_token,
                        attempt_count=0,
                        status="pending",
                        created_at=_database_now(db),
                        updated_at=_database_now(db),
                    )
                )
                operation_refs.append(
                    {"tool_call_id": call["id"], "operation_id": operation_id}
                )

            db.flush()
            safe_calls = [
                {
                    **call,
                    "args": _redact_arguments(call["name"], call["args"]),
                }
                for call in calls
            ]
            batch_hash = hashlib.sha256(
                "\0".join(call["id"] for call in calls).encode("utf-8")
            ).hexdigest()
            append_conversation_event_in_transaction(
                db,
                business_id=claim.business_id,
                session_id=active_session.id,
                sender="assistant",
                message="",
                event_type="tool_call",
                tool_calls=safe_calls,
                event_data={
                    "tool_operations": operation_refs,
                    "fencing_token": claim.fencing_token,
                },
                turn_id=claim.turn_id,
                idempotency_key=f"turn:{claim.turn_id}:tool-calls:{batch_hash}",
            )
    except HTTPException:
        raise


def _parse_tool_output(content: Any) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _safe_tool_content(*, succeeded: bool, error_code: str | None = None) -> str:
    payload: dict[str, Any] = {
        "success": succeeded,
        "message": "Tool operation completed." if succeeded else "Tool operation failed.",
    }
    if error_code and _SAFE_ERROR_CODE.fullmatch(error_code):
        payload["error_code"] = error_code
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _stored_tool_message(
    db: Session,
    operation: ConversationToolOperation,
    tool_call_id: str,
) -> ToolMessage | None:
    event = db.scalar(
        select(ConversationMessage)
        .where(
            ConversationMessage.tool_operation_id == operation.id,
            ConversationMessage.tool_call_id == tool_call_id,
        )
        .order_by(ConversationMessage.sequence_no.desc())
        .limit(1)
    )
    if event is None:
        return None
    return ToolMessage(
        content=event.message,
        tool_call_id=event.tool_call_id or tool_call_id,
        name=event.tool_name or operation.tool_name,
        status="error" if event.event_type == "tool_error" else "success",
    )


def _operation_entity_reference(
    tool_name: str,
    output: dict[str, Any],
) -> tuple[str | None, str | None]:
    entity_type = _ENTITY_TYPES.get(tool_name)
    if entity_type is None:
        return None, None
    data = output.get("data")
    if not isinstance(data, dict):
        return None, None
    entity_id = data.get(f"{entity_type}_id") or data.get("id")
    if entity_id is None:
        return None, None
    return entity_type, str(entity_id)[:64]


def _authoritative_result_reference(
    db: Session,
    operation: ConversationToolOperation,
) -> tuple[str, str] | None:
    if (
        operation.tool_name == "create_customer"
        and operation.result_entity_type is None
        and operation.result_entity_id is None
    ):
        customer_id = db.scalar(
            select(ConversationSession.customer_id)
            .where(
                ConversationSession.id == operation.session_id,
                ConversationSession.business_id == operation.business_id,
                ConversationSession.customer_id.is_not(None),
                ConversationSession.customer_verified_at.is_not(None),
                ConversationSession.verified_phone_hash.is_not(None),
            )
            .with_for_update()
        )
        if customer_id is None:
            return None
        customer_exists = db.scalar(
            select(Customer.id)
            .where(
                Customer.id == customer_id,
                Customer.business_id == operation.business_id,
            )
            .with_for_update()
        )
        if customer_exists is not None:
            return "customer", str(customer_exists)
        return None

    model = _RECONCILABLE_ENTITIES.get(
        (operation.tool_name, operation.result_entity_type)
    )
    if model is None or operation.result_entity_id is None:
        return None
    try:
        entity_id = int(operation.result_entity_id)
    except (TypeError, ValueError):
        return None
    found_id = db.scalar(
        select(model.id).where(
            model.id == entity_id,
            model.business_id == operation.business_id,
        ).with_for_update()
    )
    if found_id is None:
        return None
    return str(operation.result_entity_type), str(found_id)


def _append_tool_result(
    db: Session,
    *,
    claim: ConversationTurnClaim,
    operation: ConversationToolOperation,
    succeeded: bool,
    error_code: str | None,
    tool_call_id: str | None = None,
) -> None:
    entity_type = operation.result_entity_type
    entity_id = operation.result_entity_id
    result_call_id = tool_call_id or operation.tool_call_id
    if result_call_id is None:
        raise RuntimeError("Tool result event requires a tool-call ID.")
    call_id_hash = hashlib.sha256(result_call_id.encode("utf-8")).hexdigest()
    append_conversation_event_in_transaction(
        db,
        business_id=claim.business_id,
        session_id=claim.session_id,
        sender="tool",
        message=_safe_tool_content(succeeded=succeeded, error_code=error_code),
        event_type="tool_result" if succeeded else "tool_error",
        event_data={
            "operation_id": operation.id,
            "result_entity_type": entity_type,
            "result_entity_id": entity_id,
        },
        tool_call_id=result_call_id,
        tool_name=operation.tool_name,
        turn_id=claim.turn_id,
        tool_operation_id=operation.id,
        idempotency_key=f"tool-operation:{operation.id}:result:{call_id_hash}",
    )


def _execute_claimed_operation(
    request: Any,
    execute: Callable[[Any], ToolMessage],
    *,
    claim: ConversationTurnClaim,
    parent_context: Any,
    session_factory: sessionmaker,
) -> ToolMessage:
    call = request.tool_call
    call_id = call.get("id")
    tool_name = call.get("name")
    arguments = call.get("args")
    if not isinstance(call_id, str) or not isinstance(tool_name, str) or not isinstance(arguments, dict):
        raise HTTPException(status_code=422, detail="Malformed tool execution request.")
    argument_hash = hashlib.sha256(
        _canonical_json(arguments).encode("utf-8")
    ).hexdigest()
    operation_key = hashlib.sha256(
        f"{tool_name}\0{argument_hash}".encode("utf-8")
    ).hexdigest()

    replay: ToolMessage | None = None
    committed_operation_context: Any | None = None
    with session_factory() as operation_db:
        try:
            with operation_db.begin():
                _lock_and_validate_ownership(operation_db, claim)
                operation = operation_db.scalar(
                    select(ConversationToolOperation)
                    .where(
                        ConversationToolOperation.turn_id == claim.turn_id,
                        ConversationToolOperation.tool_call_id == call_id,
                    )
                    .with_for_update()
                )
                if operation is None:
                    operation = operation_db.scalar(
                        select(ConversationToolOperation)
                        .where(
                            ConversationToolOperation.turn_id == claim.turn_id,
                            ConversationToolOperation.operation_key == operation_key,
                        )
                        .with_for_update()
                    )
                if operation is None or (
                    operation.tool_name != tool_name
                    or operation.argument_hash != argument_hash
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Tool operation does not match its durable claim.",
                    )
                if operation.status in {"succeeded", "failed"}:
                    replay = _stored_tool_message(operation_db, operation, call_id)
                    if replay is None:
                        _append_tool_result(
                            operation_db,
                            claim=claim,
                            operation=operation,
                            succeeded=operation.status == "succeeded",
                            error_code=operation.error_code,
                            tool_call_id=call_id,
                        )
                        replay = ToolMessage(
                            content=_safe_tool_content(
                                succeeded=operation.status == "succeeded",
                                error_code=operation.error_code,
                            ),
                            tool_call_id=call_id,
                            name=tool_name,
                            status=(
                                "success"
                                if operation.status == "succeeded"
                                else "error"
                            ),
                        )
                elif operation.status != "pending":
                    raise HTTPException(
                        status_code=409,
                        detail="This tool operation requires reconciliation.",
                    )
                elif operation.claim_fencing_token != claim.fencing_token:
                    raise HTTPException(
                        status_code=409,
                        detail="Tool operation belongs to a stale turn owner.",
                    )
                else:
                    operation.status = "running"
                    operation.attempt_count += 1
                    operation.updated_at = _database_now(operation_db)
                    operation_db.flush()

                    operation_context = replace(
                        parent_context,
                        db=operation_db,
                        operation_transaction_managed=True,
                    )
                    context_token = set_context(operation_context)
                    try:
                        result = execute(request)
                    finally:
                        reset_context(context_token)

                    output = _parse_tool_output(result.content)
                    succeeded = result.status != "error" and output.get("success") is not False
                    if not succeeded:
                        raise _ToolExecutionFailed(result)
                    _lock_and_validate_ownership(operation_db, claim)
                    entity_type, entity_id = _operation_entity_reference(
                        tool_name,
                        output,
                    )
                    if (
                        tool_name == "create_customer"
                        and operation_context.customer_id is not None
                    ):
                        entity_type = "customer"
                        entity_id = str(operation_context.customer_id)
                    operation.status = "succeeded"
                    operation.completed_at = _database_now(operation_db)
                    operation.result_entity_type = entity_type
                    operation.result_entity_id = entity_id
                    operation.updated_at = operation.completed_at
                    _append_tool_result(
                        operation_db,
                        claim=claim,
                        operation=operation,
                        succeeded=True,
                        error_code=operation.error_code,
                    )
                    replay = result
                    committed_operation_context = operation_context
        except _ToolExecutionFailed as exc:
            with operation_db.begin():
                _lock_and_validate_ownership(operation_db, claim)
                operation = operation_db.scalar(
                    select(ConversationToolOperation)
                    .where(
                        ConversationToolOperation.turn_id == claim.turn_id,
                        ConversationToolOperation.operation_key == operation_key,
                    )
                    .with_for_update()
                )
                if operation is None or operation.status != "pending":
                    raise HTTPException(
                        status_code=409,
                        detail="Tool operation state changed during failure handling.",
                    )
                operation.attempt_count += 1
                operation.status = "failed"
                operation.completed_at = _database_now(operation_db)
                operation.updated_at = operation.completed_at
                operation.error_code = "tool_execution_failed"
                _append_tool_result(
                    operation_db,
                    claim=claim,
                    operation=operation,
                    succeeded=False,
                    error_code=operation.error_code,
                )
            return ToolMessage(
                content=_safe_tool_content(
                    succeeded=False,
                    error_code="tool_execution_failed",
                ),
                tool_call_id=call_id,
                name=tool_name,
                status="error",
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning(
                "Conversation tool operation failed (%s)",
                type(exc).__name__,
            )
            raise

        if committed_operation_context is not None:
            parent_context.customer_id = committed_operation_context.customer_id
            parent_context.customer_phone = committed_operation_context.customer_phone
            parent_context.customer_verified = (
                committed_operation_context.customer_verified
            )
            parent_context.verified_phone_hash = (
                committed_operation_context.verified_phone_hash
            )

    if replay is not None:
        return replay
    raise RuntimeError("Tool operation finished without a result.")


def wrap_tool_call(request: Any, execute: Callable[[Any], ToolMessage]) -> ToolMessage:
    context = get_context()
    claim = getattr(context, "turn_claim", None)
    session_factory = getattr(context, "operation_session_factory", None)
    if claim is None or session_factory is None:
        return execute(request)
    return _execute_claimed_operation(
        request,
        execute,
        claim=claim,
        parent_context=context,
        session_factory=session_factory,
    )


def _tool_call_ids_for_operation(
    db: Session,
    operation: ConversationToolOperation,
) -> list[str]:
    events = db.scalars(
        select(ConversationMessage).where(
            ConversationMessage.turn_id == operation.turn_id,
            ConversationMessage.event_type == "tool_call",
        )
    ).all()
    call_ids = []
    for event in events:
        event_data = event.event_data
        references = (
            event_data.get("tool_operations")
            if isinstance(event_data, dict)
            else None
        )
        if not isinstance(references, list):
            continue
        operation_call_ids = {
            reference.get("tool_call_id")
            for reference in references
            if isinstance(reference, dict)
            and reference.get("operation_id") == operation.id
            and isinstance(reference.get("tool_call_id"), str)
        }
        if operation_call_ids:
            call_ids.extend(
                call["id"]
                for call in event.tool_calls or []
                if isinstance(call, dict)
                and isinstance(call.get("id"), str)
                and call.get("id") in operation_call_ids
                and call.get("id")
            )
    return list(dict.fromkeys(call_ids))


def recover_pending_tool_operations(
    db: Session,
    claim: ConversationTurnClaim,
) -> None:
    unresolved_operation = False
    with db.begin():
        _lock_and_validate_ownership(db, claim)
        recoverable = db.scalars(
            select(ConversationToolOperation)
            .where(
                ConversationToolOperation.turn_id == claim.turn_id,
                ConversationToolOperation.status.in_(("pending", "uncertain")),
                (
                    ConversationToolOperation.claim_fencing_token.is_(None)
                    | (
                        ConversationToolOperation.claim_fencing_token
                        != claim.fencing_token
                    )
                ),
            )
            .order_by(ConversationToolOperation.created_at)
            .with_for_update()
        ).all()
        for operation in recoverable:
            call_ids = _tool_call_ids_for_operation(db, operation)
            if not call_ids and operation.tool_call_id is not None:
                call_ids = [operation.tool_call_id]
            if not call_ids:
                operation.status = "uncertain"
                operation.updated_at = _database_now(db)
                operation.error_code = "missing_tool_call_identity"
                unresolved_operation = True
                continue
            if operation.status == "uncertain":
                result_reference = _authoritative_result_reference(db, operation)
                if result_reference is None:
                    unresolved_operation = True
                    continue
                operation.status = "succeeded"
                operation.result_entity_type, operation.result_entity_id = (
                    result_reference
                )
                operation.claim_fencing_token = claim.fencing_token
                operation.completed_at = _database_now(db)
                operation.updated_at = operation.completed_at
                operation.error_code = None
                for call_id in call_ids:
                    _append_tool_result(
                        db,
                        claim=claim,
                        operation=operation,
                        succeeded=True,
                        error_code=None,
                        tool_call_id=call_id,
                    )
                continue
            operation.status = "failed"
            operation.completed_at = _database_now(db)
            operation.updated_at = operation.completed_at
            operation.claim_fencing_token = claim.fencing_token
            operation.error_code = "not_committed_before_recovery"
            for call_id in call_ids:
                _append_tool_result(
                    db,
                    claim=claim,
                    operation=operation,
                    succeeded=False,
                    error_code=operation.error_code,
                    tool_call_id=call_id,
                )
    if unresolved_operation:
        with db.begin():
            _, turn = _lock_session_and_turn(db, claim)
            if (
                turn.status == "running"
                and turn.fencing_token == claim.fencing_token
            ):
                now = _database_now(db)
                turn.status = "failed"
                turn.completed_at = now
                turn.lease_expires_at = None
                turn.failure_code = "execution_outcome_unknown"
                turn.updated_at = now
                db.flush()
        raise HTTPException(
            status_code=409,
            detail=(
                "A tool operation remains uncertain and requires manual "
                "reconciliation; it was not retried."
            ),
        )
