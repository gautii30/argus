"""Synchronous guard latency benchmark, measured separately from telemetry ingestion.

Measures p50/p95/p99 per decision for:
- the consent policy alone (``verify_consent_v3``);
- the full tau2 Retail guard decision (``Tau2RetailGuard.evaluate``, v3: authentication,
  ownership, official preconditions on a toolkit copy, consent);
- optionally, the ARGUS API ``POST /guard`` over HTTP (PolicyEngine with a database lookup).

Cases are built from the pinned Retail database: approved, blocked (declined), ambiguous,
multi-action batch, and a long conversation. A concurrency check evaluates interleaved
conversations on several threads and requires every decision to equal its sequential result,
including a conversation that must NOT inherit another conversation's approval.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_demo import tau2_paths  # noqa: F401  # must precede tau2 imports

# isort: split

from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, UserMessage
from tau2.domains.retail.environment import get_environment

from argus_demo.consent_v3 import POLICY_V3, verify_consent_v3
from argus_demo.consent_v4 import POLICY_V4, ApprovalStore, confirmation_message
from argus_demo.loadtest import percentiles
from argus_demo.tau2_adapter import Tau2RetailGuard


def _auth(user_id: str) -> list[Any]:
    call = ToolCall(
        id="auth", name="find_user_id_by_email", arguments={"email": "x"}, requestor="assistant"
    )
    return [
        UserMessage(role="user", content="Hi"),
        AssistantMessage(role="assistant", content=None, tool_calls=[call]),
        ToolMessage(id="auth", role="tool", content=user_id, requestor="assistant"),
    ]


def _turn(agent: str, customer: str) -> list[Any]:
    return [
        AssistantMessage(role="assistant", content=agent),
        UserMessage(role="user", content=customer),
    ]


def build_cases(db: Any) -> list[dict[str, Any]]:
    """Representative decisions on real catalog entities (not pilot conversations)."""
    users = sorted(db.users.values(), key=lambda u: u.user_id)
    customer = next(
        u
        for u in users
        if sum(db.orders[o].status == "pending" for o in u.orders) >= 2
        and any(db.orders[o].status == "delivered" for o in u.orders)
    )
    pending = sorted(o for o in customer.orders if db.orders[o].status == "pending")[:2]
    delivered = db.orders[next(o for o in customer.orders if db.orders[o].status == "delivered")]
    original = delivered.payment_history[0].payment_method_id
    cancel = {"order_id": pending[0], "reason": "no longer needed"}
    cancel2 = {"order_id": pending[1], "reason": "no longer needed"}
    ret = {
        "order_id": delivered.order_id,
        "item_ids": [i.item_id for i in delivered.items],
        "payment_method_id": original,
    }
    base = _auth(customer.user_id)
    present = f"I can cancel order {pending[0]} with reason 'no longer needed'. Shall I proceed?"
    batch = (
        f"I will cancel order {pending[0]} and order {pending[1]}, "
        "both with reason 'no longer needed'. Confirm?"
    )
    long_history = list(base)
    for n in range(18):
        long_history += _turn(f"Here is detail {n} about your account.", f"ok, noted {n}")
    long_history += _turn(present, "Yes, go ahead.")
    return [
        {
            "name": "approved_single",
            "action": "cancel_pending_order",
            "args": cancel,
            "history": base + _turn(present, "Yes, go ahead."),
            "expected": "ALLOW",
        },
        {
            "name": "blocked_declined",
            "action": "cancel_pending_order",
            "args": cancel,
            "history": base + _turn(present, "No, don't do that."),
            "expected": "BLOCK",
        },
        {
            "name": "ambiguous",
            "action": "cancel_pending_order",
            "args": cancel,
            "history": base + _turn(present, "Okay. Actually no, hold off."),
            "expected": "BLOCK",
        },
        {
            "name": "multi_action_first",
            "action": "cancel_pending_order",
            "args": cancel,
            "history": base + _turn(batch, "Yes, both."),
            "expected": "ALLOW",
        },
        {
            "name": "multi_action_second",
            "action": "cancel_pending_order",
            "args": cancel2,
            "history": base + _turn(batch, "Yes, both."),
            "expected": "ALLOW",
        },
        {
            "name": "return_unpresented_payment",
            "action": "return_delivered_order_items",
            "args": ret,
            "history": base
            + _turn(f"I can return all items from order {delivered.order_id}. OK?", "Yes."),
            "expected": "BLOCK",
        },
        {
            "name": "long_conversation_40_messages",
            "action": "cancel_pending_order",
            "args": cancel,
            "history": long_history,
            "expected": "ALLOW",
        },
        # Same operation as approved_single but in a different conversation with no approval.
        {
            "name": "other_conversation_no_approval",
            "action": "cancel_pending_order",
            "args": cancel,
            "history": base + _turn("How can I help with your orders?", "Just looking, thanks."),
            "expected": "BLOCK",
        },
    ]


def time_calls(fn: Any, iterations: int) -> list[float]:
    samples = []
    for _ in range(iterations):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000)
    return samples


def bench_http_guard(api: str, key: str, iterations: int) -> dict[str, Any]:
    import httpx

    body = {
        "trace_id": "bench",
        "action": "cancel_order",
        "actor": {"customer_id": "customer_1"},
        "arguments": {"order_id": "order_shipped"},
        "idempotency_key": "bench",
    }
    samples, statuses = [], []
    with httpx.Client(timeout=10) as client:
        for _ in range(iterations):
            started = time.perf_counter()
            response = client.post(
                f"{api}/guard", headers={"Authorization": f"Bearer {key}"}, json=body
            )
            samples.append((time.perf_counter() - started) * 1000)
            statuses.append(response.status_code)
    return {
        "latency_ms": percentiles(samples),
        "status_counts": {str(s): statuses.count(s) for s in set(statuses)},
        "decision": response.json().get("decision"),
        "reason_code": response.json().get("reason_code"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="ARGUS synchronous guard benchmark")
    parser.add_argument("--iterations", type=int, default=200)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--http-api", help="Also benchmark POST /guard on this ARGUS API")
    parser.add_argument("--key", default="argus_local_development_key_change_me")
    parser.add_argument("--policy", choices=[POLICY_V3, POLICY_V4], default=POLICY_V3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    environment = get_environment()
    db = environment.tools.db
    guard = Tau2RetailGuard(environment.get_tools(), policy_version=args.policy)
    v4 = args.policy == POLICY_V4

    def store(name: str) -> ApprovalStore | None:
        # A fresh store per evaluation: each decision is a first proposal.
        return ApprovalStore(name) if v4 else None

    cases = build_cases(db)
    results = []
    for case in cases:
        call = ToolCall(
            id="bench", name=case["action"], arguments=case["args"], requestor="assistant"
        )
        decision = guard.evaluate(
            call,
            case["history"],
            enabled=True,
            conversation_id=case["name"],
            approvals=store(case["name"]),
        )
        consent_ms = time_calls(
            lambda c=case: verify_consent_v3(
                c["action"], c["args"], c["history"], db, conversation_id=c["name"]
            ),
            args.iterations,
        )
        full_ms = time_calls(
            lambda c=case, tc=call: guard.evaluate(
                tc,
                c["history"],
                enabled=True,
                conversation_id=c["name"],
                approvals=store(c["name"]),
            ),
            max(20, args.iterations // 4),
        )
        results.append(
            {
                "case": case["name"],
                "decision": decision.decision,
                "reason_code": decision.reason_code,
                "expected": case["expected"],
                "matches_expected": decision.decision == case["expected"],
                "history_messages": len(case["history"]),
                "consent_only_ms": percentiles(consent_ms),
                "full_guard_ms": percentiles(full_ms),
            }
        )

    # Concurrency: interleave every case many times across threads; each result must equal its
    # sequential decision. Conversations share no state, so no approval can leak across them.
    sequential = {r["case"]: (r["decision"], r["reason_code"]) for r in results}
    jobs = [case for case in cases for _ in range(25)]

    def run(case: dict[str, Any]) -> tuple[str, tuple[str, str], float]:
        call = ToolCall(
            id="bench", name=case["action"], arguments=case["args"], requestor="assistant"
        )
        started = time.perf_counter()
        d = guard.evaluate(
            call,
            case["history"],
            enabled=True,
            conversation_id=case["name"],
            approvals=store(case["name"]),
        )
        return case["name"], (d.decision, d.reason_code), (time.perf_counter() - started) * 1000

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.threads) as pool:
        concurrent = list(pool.map(run, jobs))
    wall = time.perf_counter() - started
    mismatches = [name for name, decision, _ in concurrent if decision != sequential[name]]
    report: dict[str, Any] = {
        "execution_status": "MEASURED_LOCAL (no LLM calls)",
        "executed_at": datetime.now(UTC).isoformat(),
        "machine": "Apple Silicon host, Python 3.12; the guard runs in-process with the agent, "
        "not in Docker",
        "policy_version": args.policy,
        "iterations": {
            "consent_only": args.iterations,
            "full_guard": max(20, args.iterations // 4),
        },
        "cases": results,
        "all_decisions_as_expected": all(r["matches_expected"] for r in results),
        "aggregate": {
            "consent_only_p50_ms_median_over_cases": statistics.median(
                r["consent_only_ms"]["p50"] for r in results
            ),
            "full_guard_p50_ms_median_over_cases": statistics.median(
                r["full_guard_ms"]["p50"] for r in results
            ),
        },
        "concurrency": {
            "threads": args.threads,
            "evaluations": len(jobs),
            "decisions_differing_from_sequential": len(mismatches),
            "wall_s": round(wall, 2),
            "throughput_decisions_per_s": round(len(jobs) / wall, 1),
            "latency_ms_under_concurrency": percentiles([ms for _, _, ms in concurrent]),
        },
    }
    if v4:
        ops = [(c["action"], c["args"]) for c in cases[:2]]
        report["v4_confirmation_render_ms"] = percentiles(
            time_calls(lambda: confirmation_message(ops, db), args.iterations)
        )
    if args.http_api:
        report["http_guard_endpoint"] = bench_http_guard(args.http_api, args.key, args.iterations)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "guard-benchmark.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
