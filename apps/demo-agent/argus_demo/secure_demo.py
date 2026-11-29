"""Independent synthetic ARGUS consent demo. This module does not import Tau2."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx


class DemoFailure(RuntimeError):
    pass


def _require(response: httpx.Response, expected: int, step: str) -> dict[str, Any]:
    if response.status_code != expected:
        raise DemoFailure(f"{step} failed with HTTP {response.status_code}: {response.text}")
    body = response.json()
    if not isinstance(body, dict):
        raise DemoFailure(f"{step} returned a non-object response")
    return body


def _reason(response: httpx.Response) -> str | None:
    body = response.json()
    if not isinstance(body, dict) or not isinstance(body.get("detail"), dict):
        return None
    reason = body["detail"].get("reason_code")
    return reason if isinstance(reason, str) else None


def run_demo(
    client: Any,
    *,
    project_key: str,
    actor_token: str,
    order_id: str = "order_pending",
    verify_persisted_trace: bool = True,
    poll_attempts: int = 20,
    poll_delay_seconds: float = 0.25,
) -> dict[str, Any]:
    """Run the local SIMULATED flow against an HTTP-compatible client."""
    conversation_id = f"secure-demo-{uuid4().hex}"
    operation_id = f"secure-demo-operation-{uuid4().hex}"
    headers = {
        "Authorization": f"Bearer {project_key}",
        "X-Argus-Actor-Token": actor_token,
        "Content-Type": "application/json",
    }
    proposal = _require(
        client.post(
            "/consent/proposals",
            headers=headers,
            json={
                "conversation_id": conversation_id,
                "action": "cancel_order",
                "order_id": order_id,
            },
        ),
        201,
        "proposal",
    )
    approval_id = str(proposal["approval_id"])
    _require(
        client.post(
            f"/consent/proposals/{approval_id}/reply",
            headers=headers,
            json={"conversation_id": conversation_id, "reply": "yes"},
        ),
        200,
        "confirmation",
    )
    execute_url = f"/consent/proposals/{approval_id}/execute"
    exact = {
        "conversation_id": conversation_id,
        "operation_id": operation_id,
        "action": "cancel_order",
        "arguments": {"order_id": order_id},
    }
    altered = {**exact, "arguments": {"order_id": f"{order_id}-altered"}}
    altered_response = client.post(execute_url, headers=headers, json=altered)
    if altered_response.status_code != 409 or _reason(altered_response) != (
        "APPROVAL_ARGUMENT_MISMATCH"
    ):
        raise DemoFailure("altered operation did not fail closed")

    first = _require(client.post(execute_url, headers=headers, json=exact), 200, "execution")
    replay = _require(client.post(execute_url, headers=headers, json=exact), 200, "retry")
    if first.get("idempotent_replay") is not False or replay.get("idempotent_replay") is not True:
        raise DemoFailure("stable operation id did not produce an idempotent replay")

    reused = {**exact, "operation_id": f"secure-demo-operation-{uuid4().hex}"}
    reused_response = client.post(execute_url, headers=headers, json=reused)
    if reused_response.status_code != 409 or _reason(reused_response) != (
        "APPROVAL_ALREADY_CONSUMED"
    ):
        raise DemoFailure("consumed approval accepted a different request")

    event_id = f"event_{uuid4().hex}"
    trace_id = f"trace_{uuid4().hex}"
    _require(
        client.post(
            "/events/batch",
            headers=headers,
            json={
                "events": [
                    {
                        "event_id": event_id,
                        "trace_id": trace_id,
                        "parent_span_id": None,
                        "event_type": "secure_consent.execution",
                        "agent_version": "independent-mock-order-v1",
                        "prompt_version": "offline-deterministic-v1",
                        "payload": {
                            "simulation": "SIMULATED",
                            "action": "cancel_order",
                            "decision": "ALLOW",
                            "operation_id": operation_id,
                            "approval_id": approval_id,
                            "order_id": order_id,
                            "result_status": str(first["status"]),
                        },
                        "duration_ms": 0,
                        "task_success": True,
                        "occurred_at": datetime.now(UTC).isoformat(),
                    }
                ]
            },
        ),
        202,
        "telemetry admission",
    )

    persisted = False
    if verify_persisted_trace:
        for _ in range(poll_attempts):
            traces = client.get("/traces", headers=headers, params={"limit": 100})
            if traces.status_code == 200 and any(
                row.get("event_id") == event_id for row in traces.json()
            ):
                persisted = True
                break
            time.sleep(poll_delay_seconds)
    if verify_persisted_trace and not persisted:
        raise DemoFailure("telemetry was accepted but not observed in PostgreSQL before timeout")

    return {
        "simulation": "SIMULATED",
        "approval_id": approval_id,
        "operation_id": operation_id,
        "altered_action": "rejected",
        "first_execution": "executed",
        "same_request_retry": "idempotent_replay",
        "different_request_retry": "rejected",
        "telemetry_event_id": event_id,
        "telemetry_persisted": persisted,
    }


def main() -> None:
    project_key = os.environ.get("ARGUS_PROJECT_API_KEY")
    actor_token = os.environ.get("ARGUS_DEMO_ACTOR_TOKEN")
    if not project_key or not actor_token:
        raise SystemExit("Set ARGUS_PROJECT_API_KEY and ARGUS_DEMO_ACTOR_TOKEN.")
    base_url = os.environ.get("ARGUS_API_URL", "http://localhost:8000")
    order_id = os.environ.get("ARGUS_DEMO_ORDER_ID", "order_pending")
    with httpx.Client(base_url=base_url, timeout=10) as client:
        result = run_demo(
            client,
            project_key=project_key,
            actor_token=actor_token,
            order_id=order_id,
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
