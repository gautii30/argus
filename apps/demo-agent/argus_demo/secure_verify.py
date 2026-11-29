"""Live verification of the secure consent API and telemetry admission (SIMULATED data).

Runs against a running local stack. Each check uses its own fresh synthetic pending order
(created beforehand with ``python -m argus_api.demo_order``). Checks:

- execution without an approval, and with an approval that has no customer reply;
- cross-conversation and cross-actor use of an approval;
- concurrent executions with different operation ids (exactly one may mutate) and with the same
  operation id (one execution, the rest idempotent replays);
- sanitization before queue admission (read straight from the SQS-compatible queue while the
  worker is paused by the caller), then sanitized persistence in PostgreSQL.
"""

from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx

SECRETS = {
    "email": "jane.secret@example.test",
    "authorization": "Bearer sk-live-should-never-be-queued",
    "password": "hunter2-never-queue",
    "api_key": "ak_should_never_be_queued",
    "card_number": "4111111111111111",
    "cvv": "987",
    "address": "1 Secret Street",
}


class Verifier:
    def __init__(self, api: str, project_key: str, actor_token: str) -> None:
        self.api = api
        self.headers = {
            "Authorization": f"Bearer {project_key}",
            "X-Argus-Actor-Token": actor_token,
        }
        self.client = httpx.Client(base_url=api, timeout=15, headers=self.headers)

    def propose(self, conversation: str, order_id: str) -> dict[str, Any]:
        r = self.client.post(
            "/consent/proposals",
            json={"conversation_id": conversation, "action": "cancel_order", "order_id": order_id},
        )
        r.raise_for_status()
        body: dict[str, Any] = r.json()
        return body

    def reply(self, approval_id: str, conversation: str, text: str) -> httpx.Response:
        return self.client.post(
            f"/consent/proposals/{approval_id}/reply",
            json={"conversation_id": conversation, "reply": text},
        )

    def execute(
        self,
        approval_id: str,
        conversation: str,
        order_id: str,
        operation_id: str,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        body = {
            "conversation_id": conversation,
            "operation_id": operation_id,
            "action": "cancel_order",
            "arguments": {"order_id": order_id},
        }
        with httpx.Client(base_url=self.api, timeout=15, headers=headers or self.headers) as client:
            return client.post(f"/consent/proposals/{approval_id}/execute", json=body)


def reason(response: httpx.Response) -> str | None:
    try:
        detail = response.json().get("detail")
    except Exception:
        return None
    return detail.get("reason_code") if isinstance(detail, dict) else None


def check_missing_and_unanswered(v: Verifier, order_id: str) -> dict[str, Any]:
    conversation = f"verify-{uuid4().hex}"
    missing = v.execute(f"approval_{uuid4().hex}", conversation, order_id, f"op-{uuid4().hex}")
    proposal = v.propose(conversation, order_id)
    unanswered = v.execute(proposal["approval_id"], conversation, order_id, f"op-{uuid4().hex}")
    return {
        "missing_approval": {"status": missing.status_code, "reason": reason(missing)},
        "approval_without_reply": {"status": unanswered.status_code, "reason": reason(unanswered)},
        "passed": missing.status_code >= 400 and unanswered.status_code >= 400,
    }


def check_cross_conversation_and_actor(
    v: Verifier, order_id: str, other_actor_token: str | None
) -> dict[str, Any]:
    conversation = f"verify-{uuid4().hex}"
    proposal = v.propose(conversation, order_id)
    v.reply(proposal["approval_id"], conversation, "yes").raise_for_status()
    other_conversation = v.execute(
        proposal["approval_id"], f"verify-{uuid4().hex}", order_id, f"op-{uuid4().hex}"
    )
    result: dict[str, Any] = {
        "other_conversation": {
            "status": other_conversation.status_code,
            "reason": reason(other_conversation),
        },
    }
    if other_actor_token:
        headers = {**v.headers, "X-Argus-Actor-Token": other_actor_token}
        other_actor = v.execute(
            proposal["approval_id"], conversation, order_id, f"op-{uuid4().hex}", headers
        )
        result["other_actor"] = {"status": other_actor.status_code, "reason": reason(other_actor)}
    invalid = v.execute(
        proposal["approval_id"],
        conversation,
        order_id,
        f"op-{uuid4().hex}",
        {**v.headers, "X-Argus-Actor-Token": "not-a-real-actor-token"},
    )
    result["invalid_actor_token"] = {"status": invalid.status_code, "reason": reason(invalid)}
    result["passed"] = all(r["status"] >= 400 for r in result.values() if isinstance(r, dict))
    return result


def check_concurrency(
    v: Verifier, order_id: str, same_operation: bool, parallel: int = 10
) -> dict[str, Any]:
    conversation = f"verify-{uuid4().hex}"
    proposal = v.propose(conversation, order_id)
    v.reply(proposal["approval_id"], conversation, "yes").raise_for_status()
    shared = f"op-{uuid4().hex}"
    operations = [shared if same_operation else f"op-{uuid4().hex}" for _ in range(parallel)]
    with ThreadPoolExecutor(max_workers=parallel) as pool:
        responses = list(
            pool.map(
                lambda op: v.execute(proposal["approval_id"], conversation, order_id, op),
                operations,
            )
        )
    executed = [
        r for r in responses if r.status_code == 200 and r.json().get("idempotent_replay") is False
    ]
    replays = [
        r for r in responses if r.status_code == 200 and r.json().get("idempotent_replay") is True
    ]
    rejected = [r for r in responses if r.status_code >= 400]
    return {
        "parallel_requests": parallel,
        "same_operation_id": same_operation,
        "executed": len(executed),
        "idempotent_replays": len(replays),
        "rejected": len(rejected),
        "rejection_reasons": sorted({str(reason(r)) for r in rejected}),
        "passed": len(executed) == 1
        and (len(replays) == parallel - 1 if same_operation else len(rejected) == parallel - 1),
    }


def send_event_with_secrets(v: Verifier, order_id: str) -> str:
    event_id = f"event_{uuid4().hex}"
    payload = {
        "simulation": "SIMULATED",
        "action": "cancel_order",
        "decision": "ALLOW",
        "order_id": order_id,
        "result_status": "cancelled",
        **SECRETS,
    }
    r = v.client.post(
        "/events/batch",
        json={
            "events": [
                {
                    "event_id": event_id,
                    "trace_id": f"trace_{uuid4().hex}",
                    "event_type": "secure_consent.execution",
                    "agent_version": "secure-verify-v1",
                    "prompt_version": "offline-deterministic-v1",
                    "payload": payload,
                    "occurred_at": datetime.now(UTC).isoformat(),
                }
            ]
        },
    )
    r.raise_for_status()
    return event_id


def queued_body(sqs_url: str, event_id: str) -> dict[str, Any] | None:
    import boto3  # type: ignore[import-untyped]

    sqs = boto3.client(
        "sqs",
        endpoint_url=sqs_url,
        region_name="us-east-1",
        aws_access_key_id="local",
        aws_secret_access_key="local",
    )
    queue = f"{sqs_url}/000000000000/argus-events"
    for _ in range(20):
        response = sqs.receive_message(
            QueueUrl=queue, MaxNumberOfMessages=10, WaitTimeSeconds=1, VisibilityTimeout=5
        )
        for message in response.get("Messages", []):
            body = json.loads(message["Body"])
            # Make every inspected message visible again immediately; the worker must process it.
            sqs.change_message_visibility(
                QueueUrl=queue, ReceiptHandle=message["ReceiptHandle"], VisibilityTimeout=0
            )
            if body.get("event", {}).get("event_id") == event_id:
                found: dict[str, Any] = body
                return found
    return None


def secrets_present(value: Any) -> list[str]:
    text = json.dumps(value)
    return sorted(k for k, secret in SECRETS.items() if secret in text or f'"{k}"' in text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Live secure-consent verification")
    parser.add_argument("--api", default=os.environ.get("ARGUS_API_URL", "http://localhost:8000"))
    parser.add_argument("--sqs", default="http://localhost:9324")
    parser.add_argument("--orders", nargs=4, required=True, help="four fresh pending order ids")
    parser.add_argument("--phase", choices=["consent", "queue", "persisted"], required=True)
    parser.add_argument("--event-id")
    parser.add_argument("--other-actor-token")
    args = parser.parse_args()
    v = Verifier(
        args.api, os.environ["ARGUS_PROJECT_API_KEY"], os.environ["ARGUS_DEMO_ACTOR_TOKEN"]
    )
    report: dict[str, Any]
    if args.phase == "consent":
        report = {
            "missing_and_unanswered": check_missing_and_unanswered(v, args.orders[0]),
            "cross_conversation_and_actor": check_cross_conversation_and_actor(
                v, args.orders[1], args.other_actor_token
            ),
            "concurrent_distinct_operation_ids": check_concurrency(
                v, args.orders[2], same_operation=False
            ),
            "concurrent_same_operation_id": check_concurrency(
                v, args.orders[3], same_operation=True
            ),
        }
    elif args.phase == "queue":
        event_id = send_event_with_secrets(v, args.orders[0])
        body = queued_body(args.sqs, event_id)
        report = {
            "event_id": event_id,
            "queued_message_found": body is not None,
            "queued_payload": body.get("event", {}).get("payload") if body else None,
            "secret_fields_or_values_in_queue": secrets_present(body) if body else None,
        }
    else:
        traces = v.client.get("/traces", params={"limit": 200}).json()
        row = next((t for t in traces if t.get("event_id") == args.event_id), None)
        report = {
            "event_id": args.event_id,
            "persisted": row is not None,
            "persisted_payload": row.get("payload") if row else None,
            "secret_fields_or_values_in_database_row": secrets_present(row) if row else None,
        }
    report["simulation"] = "SIMULATED"
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
