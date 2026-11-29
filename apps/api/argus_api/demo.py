import logging
from datetime import UTC, datetime
from time import perf_counter
from typing import Any
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from argus_api.models import Project
from argus_api.policy import PolicyEngine
from argus_api.queue import EventPublisher, MemoryPublisher, SanitizingPublisher
from argus_api.retail import DomainError, RetailService
from argus_api.schemas import Actor, DemoRequest, DemoResult, GuardRequest
from argus_api.telemetry import drain_memory_messages

logger = logging.getLogger("argus.demo")


def run_scripted_demo(
    session: Session,
    project: Project,
    request: DemoRequest,
    publisher: EventPublisher,
    *,
    actor_id: str,
) -> DemoResult:
    """Deterministic scripted agent. This is a simulation, not LLM reasoning."""
    started = perf_counter()
    trace_id = f"trace_{uuid4().hex}"
    action = "cancel_order"
    arguments = {"order_id": request.order_id}
    guard_request = GuardRequest(
        trace_id=trace_id,
        action=action,
        actor=Actor(customer_id=actor_id),
        arguments=arguments,
        provenance="SIMULATED",
    )
    decision = None
    tool_invoked = False
    tool_result: dict[str, Any] | None = None
    tool_error: dict[str, Any] | None = None
    if request.guard_enabled:
        engine = PolicyEngine(session, project.id)
        try:
            decision = engine.evaluate(guard_request)
        except SQLAlchemyError:
            session.rollback()
            decision = engine.fail_closed(guard_request)
    if decision is None or decision.decision == "ALLOW":
        tool_invoked = True
        try:
            tool_result = RetailService(session, project.id).cancel_order(
                order_id=request.order_id,
                customer_id=actor_id,
                idempotency_key=f"{trace_id}:cancel_order",
            )
        except DomainError as exc:
            session.rollback()
            tool_error = exc.as_dict()
    if decision and decision.decision != "ALLOW":
        alternative = (
            f" I can instead try {decision.allowed_alternatives[0].replace('_', ' ')}."
            if decision.allowed_alternatives
            else ""
        )
        response = f"I couldn't cancel the order: {decision.explanation}{alternative}"
    elif tool_error:
        response = f"The retail service rejected the cancellation: {tool_error['explanation']}"
    else:
        response = "Your order was cancelled successfully."
    task_success = bool(tool_result and tool_result.get("status") == "cancelled")
    result = DemoResult(
        trace_id=trace_id,
        proposed_action=action,
        guard_decision=decision,
        tool_invoked=tool_invoked,
        tool_result=tool_result,
        tool_error=tool_error,
        agent_response=response,
        task_success=task_success,
    )
    event = {
        "event_id": f"event_{uuid4().hex}",
        "trace_id": trace_id,
        "parent_span_id": None,
        "event_type": "agent_execution",
        "agent_version": "scripted-retail-v1",
        "prompt_version": "offline-script-v1",
        "payload": result.model_dump(mode="json"),
        "duration_ms": round((perf_counter() - started) * 1000),
        "task_success": task_success,
        "provenance": "SIMULATED",
        "occurred_at": datetime.now(UTC).isoformat(),
    }
    # Telemetry is asynchronous and best-effort: its failure must not change the outcome
    # the caller sees for a mutation that has already committed or been blocked.
    try:
        publisher.publish(project.id, [event])
        memory_publisher = (
            publisher.inner if isinstance(publisher, SanitizingPublisher) else publisher
        )
        if isinstance(memory_publisher, MemoryPublisher):
            drain_memory_messages(session, memory_publisher.messages)
        result.telemetry_status = "queued"
    except Exception:
        session.rollback()
        logger.exception("Telemetry publish failed for %s", trace_id)
        result.telemetry_status = "failed"
    return result
