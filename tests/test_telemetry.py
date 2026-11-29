from datetime import UTC, datetime

from argus_api.models import TelemetryEvent
from argus_api.queue import MemoryPublisher
from argus_api.telemetry import drain_memory_messages
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker


def event_payload(event_id: str = "event_test") -> dict[str, object]:
    return {
        "event_id": event_id,
        "trace_id": "trace_test",
        "parent_span_id": None,
        "event_type": "agent_execution",
        "agent_version": "test-v1",
        "prompt_version": "test-prompt-v1",
        "payload": {
            "simulation": "SIMULATED",
            "proposed_action": "cancel_order",
            "tool_invoked": True,
            "email": "secret@example.test",
            "address": "1 Private Street",
            "authorization": "Bearer credential",
            "password": "not-for-telemetry",
            "card_number": "4111111111111111",
            "cvv": "123",
            "nested": {"api_key": "secret", "safe": "not-allowlisted"},
        },
        "duration_ms": 12,
        "task_success": True,
        "occurred_at": datetime.now(UTC).isoformat(),
    }


def test_batch_is_accepted_only_after_queue_publish(
    client: TestClient, auth: dict[str, str], publisher: MemoryPublisher
) -> None:
    response = client.post("/events/batch", headers=auth, json={"events": [event_payload()]})
    assert response.status_code == 202
    assert response.json() == {"accepted": 1, "event_ids": ["event_test"]}
    assert len(publisher.messages) == 1
    queued = publisher.messages[0]["event"]["payload"]
    assert queued == {
        "simulation": "SIMULATED",
        "proposed_action": "cancel_order",
        "tool_invoked": True,
    }
    assert "secret" not in str(publisher.messages)


def test_duplicate_delivery_is_idempotent_and_payload_is_allowlisted(
    session_factory: sessionmaker[Session], publisher: MemoryPublisher
) -> None:
    publisher.publish("project_demo", [event_payload(), event_payload()])
    with session_factory() as session:
        assert drain_memory_messages(session, publisher.messages) == 1
        assert session.scalar(select(func.count(TelemetryEvent.id))) == 1
        row = session.scalar(select(TelemetryEvent))
        assert row is not None
        assert row.payload == {
            "simulation": "SIMULATED",
            "proposed_action": "cancel_order",
            "tool_invoked": True,
        }


def test_bad_payload_rejected_before_queue(
    client: TestClient, auth: dict[str, str], publisher: MemoryPublisher
) -> None:
    response = client.post("/events/batch", headers=auth, json={"events": [{"event_id": "broken"}]})
    assert response.status_code == 422
    assert publisher.messages == []


def test_synthetic_load_and_chaos_payloads_keep_only_measurement_fields() -> None:
    """Regression: the allowlist dropped the float send time and the level, which made the
    real-queue load test report 0 persisted events; chaos.step lost its run id entirely."""
    from argus_api.telemetry import allowlisted_payload

    raw = {
        "run_id": "run-1",
        "level": "50eps",
        "agent_id": "lt-agent-007",
        "seq": 3,
        "client_sent_at": 1793260917.609858,
        "password": "hunter2",
        "email": "a@b.test",
        "nested": {"card_number": "4111111111111111"},
    }
    for family in ("loadtest.step", "chaos.step"):
        assert allowlisted_payload(family, raw) == {
            "run_id": "run-1",
            "level": "50eps",
            "agent_id": "lt-agent-007",
            "seq": 3,
            "client_sent_at": 1793260917.609858,
        }
    assert allowlisted_payload("loadtest.step", {"client_sent_at": float("nan"), "seq": True}) == {}
