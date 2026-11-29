import math
import re
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from argus_api import provenance
from argus_api.models import TelemetryEvent
from argus_api.schemas import TelemetryEventIn

SAFE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _token(value: object) -> str | None:
    return value if isinstance(value, str) and SAFE_TOKEN.fullmatch(value) else None


def _agent_execution_payload(payload: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    if payload.get("simulation") == "SIMULATED":
        safe["simulation"] = "SIMULATED"
    action = _token(payload.get("proposed_action"))
    if action is not None:
        safe["proposed_action"] = action
    for key in ("tool_invoked", "task_success"):
        if isinstance(payload.get(key), bool):
            safe[key] = payload[key]
    decision = payload.get("guard_decision")
    if isinstance(decision, dict):
        safe_decision = {
            key: value
            for key in ("decision", "reason_code", "policy_id", "policy_version")
            if (value := _token(decision.get(key))) is not None
        }
        if safe_decision:
            safe["guard_decision"] = safe_decision
    error = payload.get("tool_error")
    if isinstance(error, dict) and (reason := _token(error.get("reason_code"))) is not None:
        safe["tool_error"] = {"reason_code": reason}
    return safe


def allowlisted_payload(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Return only fields explicitly approved for queueing and persistence."""
    if event_type == "agent_execution":
        return _agent_execution_payload(payload)
    if event_type in {"loadtest.step", "chaos.step"}:
        # Synthetic load and failure-injection telemetry. The measurement tools need the run and
        # level identifiers and the client send time (a float epoch); everything else is dropped.
        safe: dict[str, Any] = {}
        for key in ("run_id", "level", "agent_id"):
            if (token := _token(payload.get(key))) is not None:
                safe[key] = token
        seq = payload.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            safe["seq"] = seq
        sent = payload.get("client_sent_at")
        if isinstance(sent, (int, float)) and not isinstance(sent, bool) and math.isfinite(sent):
            safe["client_sent_at"] = float(sent)
        return safe
    if event_type == "secure_consent.execution":
        return {
            key: value
            for key in (
                "simulation",
                "action",
                "decision",
                "reason_code",
                "operation_id",
                "approval_id",
                "order_id",
                "result_status",
            )
            if (value := _token(payload.get(key))) is not None
        }
    # Unknown event families keep their envelope for observability, but no arbitrary payload.
    return {}


def sanitize_event_for_queue(raw_event: dict[str, Any]) -> dict[str, Any]:
    event = TelemetryEventIn.model_validate(raw_event)
    sanitized = event.model_dump(mode="json")
    sanitized["payload"] = allowlisted_payload(event.event_type, event.payload)
    # Resolved from the raw payload too, so a SIMULATED marker survives even when the
    # allowlist drops the payload of an unknown event family.
    sanitized["provenance"] = provenance.resolve(event.provenance, event.payload)
    return sanitized


def persist_event(session: Session, project_id: str, raw_event: dict[str, Any]) -> bool:
    event = TelemetryEventIn.model_validate(sanitize_event_for_queue(raw_event))
    row = TelemetryEvent(
        project_id=project_id,
        event_id=event.event_id,
        trace_id=event.trace_id,
        parent_span_id=event.parent_span_id,
        event_type=event.event_type,
        agent_version=event.agent_version,
        prompt_version=event.prompt_version,
        payload=event.payload,
        duration_ms=event.duration_ms,
        task_success=event.task_success,
        provenance=provenance.resolve(event.provenance, event.payload),
        occurred_at=event.occurred_at,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
        session.commit()
        return True
    except IntegrityError:
        session.rollback()
        return False


def drain_memory_messages(session: Session, messages: list[dict[str, Any]]) -> int:
    persisted = 0
    while messages:
        message = messages.pop(0)
        persisted += int(persist_event(session, message["project_id"], message["event"]))
    return persisted
