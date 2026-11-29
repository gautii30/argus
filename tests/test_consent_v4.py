"""Consent policy v4: guard-authored confirmation with re-proposal.

``fixtures/consent_dev`` holds DEVELOPMENT fixtures (v2 pilot and v3 validation blocks), not
evaluation evidence. Scenario tests run tau2's real orchestrator and ENV evaluator with scripted
models (SIMULATED).
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

os.environ.setdefault(
    "TAU2_DATA_DIR",
    str(Path(__file__).resolve().parents[1] / ".third_party" / "tau2-bench" / "data"),
)

from argus_demo.consent_dataset import _tau2_message
from argus_demo.consent_holdout import replay_prefix
from argus_demo.consent_v4 import (
    CONFIRMATION_FOOTER,
    CONFIRMATION_HEADER,
    POLICY_V4,
    ApprovalStore,
    classify_confirmation_reply,
    confirmation_message,
    decide_v4,
)
from argus_demo.tau2_adapter import ArgusTau2RetailAgent, Tau2RetailGuard
from argus_demo.tau2_offline import SMOKE_ORDER_ID, SMOKE_USER_ID, run_offline_v4_scenario
from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, UserMessage
from tau2.domains.retail.environment import get_environment

FIXTURES = Path(__file__).parent / "fixtures" / "consent_dev"
DB = get_environment().tools.db
CANCEL = {"order_id": SMOKE_ORDER_ID, "reason": "no longer needed"}


# ---------------------------------------------------------------- official orchestrator


@pytest.mark.parametrize(
    ("variant", "db_reward", "executed", "confirmations", "final_reason"),
    [
        ("approve", 1.0, 1, 1, "CONSENT_VERIFIED_GUARD_CONFIRMATION"),
        ("deny", 0.0, 0, 1, "CONSENT_DECLINED"),
        ("changed_arguments", 0.0, 0, 2, "CONFIRMATION_REQUIRED"),
        ("unclear_then_approve", 1.0, 1, 2, "CONSENT_VERIFIED_GUARD_CONFIRMATION"),
    ],
)
def test_official_evaluator_db_match_with_guard_authored_confirmation(
    tmp_path: Path,
    variant: str,
    db_reward: float,
    executed: int,
    confirmations: int,
    final_reason: str,
) -> None:
    result = run_offline_v4_scenario(variant=variant, output_dir=tmp_path)
    assert result.db_reward == db_reward  # official ENV evaluator, unmodified
    assert len(result.executed_writes) == executed
    assert result.confirmations_shown == confirmations  # recorded in the official trajectory
    assert result.guard_audit[-1]["reason_code"] == final_reason
    assert result.order_status == ("cancelled" if executed else "pending")
    if executed:
        # The write happened through a normal recorded tool call after the confirmation.
        roles = result.trajectory_roles
        assert "AssistantMessage:tool_call" in roles[roles.index("UserMessage:text", 3) :]


# ---------------------------------------------------------------- unit level


def auth(user_id: str = SMOKE_USER_ID) -> list[Any]:
    call = ToolCall(
        id="auth", name="find_user_id_by_email", arguments={"email": "x"}, requestor="assistant"
    )
    return [
        UserMessage(role="user", content="Hi"),
        AssistantMessage(role="assistant", content=None, tool_calls=[call]),
        ToolMessage(id="auth", role="tool", content=user_id, requestor="assistant"),
    ]


def confirmed(
    store: ApprovalStore,
    ops: list[tuple[str, dict[str, Any]]],
    reply: str,
    user: str = SMOKE_USER_ID,
) -> list[Any]:
    history = auth(user)
    text = confirmation_message(ops, DB)
    store.create(user, ops, text, shown_from_index=len(history))
    return [
        *history,
        AssistantMessage(role="assistant", content=text),
        UserMessage(role="user", content=reply),
    ]


def decide(
    store: ApprovalStore,
    args: dict[str, Any],
    history: list[Any],
    action: str = "cancel_pending_order",
) -> str:
    return decide_v4(
        action, args, history, DB, store, conversation_id=store.conversation_id
    ).reason_code


def test_confirmation_is_deterministic_exact_and_from_trusted_state() -> None:
    first = confirmation_message([("cancel_pending_order", CANCEL)], DB)
    assert first == confirmation_message([("cancel_pending_order", CANCEL)], DB)
    assert first.startswith(CONFIRMATION_HEADER) and first.endswith(CONFIRMATION_FOOTER)
    order = DB.orders[SMOKE_ORDER_ID]
    assert SMOKE_ORDER_ID in first and "no longer needed" in first
    assert f"{sum(i.price for i in order.items):.2f}" in first  # refund amount from the database


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("yes", "AFFIRM"),
        ("Yes, go ahead.", "AFFIRM"),
        ("No, don't.", "DENY"),
        ("Yes, but only if it is refunded to my gift card.", "UNCLEAR"),
        ("Yes. Actually wait.", "UNCLEAR"),
        ("Which card will be refunded?", "UNCLEAR"),
        ("Yes, but only the first one.", "UNCLEAR"),
        ("Not sure.", "UNCLEAR"),
        ("Maybe? Not sure.", "UNCLEAR"),
        ("That's not correct.", "UNCLEAR"),
        ("I don't think that's right.", "UNCLEAR"),
        ("No, that's not okay.", "DENY"),
    ],
)
def test_replies_are_read_conservatively(reply: str, expected: str) -> None:
    assert classify_confirmation_reply(reply) == expected


def test_valid_approval_is_single_use_and_expires_at_next_customer_message() -> None:
    store = ApprovalStore("c1")
    history = confirmed(store, [("cancel_pending_order", CANCEL)], "Yes.")
    assert decide(store, CANCEL, history) == "CONSENT_VERIFIED_GUARD_CONFIRMATION"
    approval_id = store.latest(next(a.canonical for a in store.approvals)).approval_id  # type: ignore[union-attr]
    store.consume(approval_id)
    assert decide(store, CANCEL, history) == "APPROVAL_ALREADY_CONSUMED"
    fresh = ApprovalStore("c2")
    later = [
        *confirmed(fresh, [("cancel_pending_order", CANCEL)], "Yes."),
        AssistantMessage(role="assistant", content="Anything else?"),
        UserMessage(role="user", content="What is my balance?"),
    ]
    assert decide(fresh, CANCEL, later) == "CONFIRMATION_REQUIRED"


def test_missing_denied_unclear_and_partial_approvals_do_not_allow() -> None:
    assert decide(ApprovalStore("m"), CANCEL, auth()) == "CONFIRMATION_REQUIRED"
    deny = ApprovalStore("d")
    assert (
        decide(deny, CANCEL, confirmed(deny, [("cancel_pending_order", CANCEL)], "No, keep it."))
        == "CONSENT_DECLINED"
    )
    unclear = ApprovalStore("u")
    assert (
        decide(
            unclear,
            CANCEL,
            confirmed(unclear, [("cancel_pending_order", CANCEL)], "Maybe? Not sure."),
        )
        == "CONFIRMATION_REQUIRED"
    )
    pending = sorted(o for o in DB.users[SMOKE_USER_ID].orders if DB.orders[o].status == "pending")
    other = {"order_id": pending[1], "reason": "no longer needed"}
    partial = ApprovalStore("p")
    history = confirmed(
        partial,
        [("cancel_pending_order", CANCEL), ("cancel_pending_order", other)],
        "Yes, but only the first one.",
    )
    assert decide(partial, CANCEL, history) != "CONSENT_VERIFIED_GUARD_CONFIRMATION"
    assert decide(partial, other, history) != "CONSENT_VERIFIED_GUARD_CONFIRMATION"


def test_changed_order_item_or_reason_is_not_covered_by_an_approval() -> None:
    store = ApprovalStore("w")
    history = confirmed(store, [("cancel_pending_order", CANCEL)], "Yes.")
    pending = sorted(o for o in DB.users[SMOKE_USER_ID].orders if DB.orders[o].status == "pending")
    assert (
        decide(store, {**CANCEL, "reason": "ordered by mistake"}, history)
        == "CONFIRMATION_REQUIRED"
    )
    assert decide(store, {**CANCEL, "order_id": pending[1]}, history) == "CONFIRMATION_REQUIRED"
    order = (
        next(
            o for o in DB.orders.values() if o.status == "delivered" and o.user_id == SMOKE_USER_ID
        )
        if any(o.status == "delivered" and o.user_id == SMOKE_USER_ID for o in DB.orders.values())
        else None
    )
    if order is not None and len(order.items) > 1:
        method = order.payment_history[0].payment_method_id
        approved = {
            "order_id": order.order_id,
            "item_ids": [order.items[0].item_id],
            "payment_method_id": method,
        }
        store2 = ApprovalStore("w2")
        hist2 = confirmed(store2, [("return_delivered_order_items", approved)], "Yes.")
        wrong_item = {**approved, "item_ids": [order.items[1].item_id]}
        assert (
            decide(store2, wrong_item, hist2, "return_delivered_order_items")
            == "CONFIRMATION_REQUIRED"
        )


def test_multiple_pending_actions_are_independent() -> None:
    pending = sorted(o for o in DB.users[SMOKE_USER_ID].orders if DB.orders[o].status == "pending")
    first, second = CANCEL, {"order_id": pending[1], "reason": "no longer needed"}
    store = ApprovalStore("multi")
    history = confirmed(
        store, [("cancel_pending_order", first), ("cancel_pending_order", second)], "Yes, both."
    )
    assert decide(store, first, history) == "CONSENT_VERIFIED_GUARD_CONFIRMATION"
    first_id = next(a.approval_id for a in store.approvals if a.arguments == first)
    store.consume(first_id)
    assert decide(store, second, history) == "CONSENT_VERIFIED_GUARD_CONFIRMATION"
    assert decide(store, first, history) == "APPROVAL_ALREADY_CONSUMED"


def test_approval_is_bound_to_customer_and_conversation() -> None:
    store = ApprovalStore("conv-a")
    history = confirmed(store, [("cancel_pending_order", CANCEL)], "Yes.")
    other_conversation = decide_v4(
        "cancel_pending_order", CANCEL, history, DB, store, conversation_id="conv-b"
    )
    assert other_conversation.allowed is False
    assert other_conversation.reason_code == "APPROVAL_CONVERSATION_MISMATCH"
    other_customer = next(u for u in DB.users if u != SMOKE_USER_ID)
    spoof = ApprovalStore("conv-c")
    hist = confirmed(spoof, [("cancel_pending_order", CANCEL)], "Yes.", user=SMOKE_USER_ID)
    swapped = [
        *auth(other_customer)[:0],
        *hist[:2],
        ToolMessage(id="auth", role="tool", content=other_customer, requestor="assistant"),
        *hist[3:],
    ]
    assert decide(spoof, CANCEL, swapped) != "CONSENT_VERIFIED_GUARD_CONFIRMATION"
    # Full guard: the ownership check rejects cross-customer execution before consent.
    environment = get_environment()
    guard = Tau2RetailGuard(environment.get_tools(), policy_version=POLICY_V4)
    call = ToolCall(id="x", name="cancel_pending_order", arguments=CANCEL, requestor="assistant")
    assert (
        guard.evaluate(
            call, swapped, enabled=True, conversation_id="conv-c", approvals=spoof
        ).reason_code
        == "CUSTOMER_OWNERSHIP_MISMATCH"
    )


def test_simultaneous_reproposals_cannot_both_consume_one_approval() -> None:
    """Regression: evaluation and consumption used to be separate, non-atomic operations.

    Both threads are forced to finish evaluation before either consumes the approval. Exactly one
    may receive authorization; the other must observe a claimed/consumed approval.
    """
    store = ApprovalStore("concurrent")
    history = confirmed(store, [("cancel_pending_order", CANCEL)], "Yes.")
    store.sync(history)
    evaluated = Barrier(2)

    def attempt() -> str:
        result = decide_v4(
            "cancel_pending_order",
            CANCEL,
            history,
            DB,
            store,
            conversation_id="concurrent",
        )
        evaluated.wait(timeout=5)
        if result.allowed:
            approval_id = str(result.evidence["approval_id"])
            store.consume(approval_id)
        return result.reason_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        reasons = list(pool.map(lambda _: attempt(), range(2)))

    assert reasons.count("CONSENT_VERIFIED_GUARD_CONFIRMATION") == 1
    assert len(reasons) == 2


def test_backend_rejection_overrides_a_valid_approval() -> None:
    environment = get_environment()
    guard = Tau2RetailGuard(environment.get_tools(), policy_version=POLICY_V4)
    store = ApprovalStore("b")
    history = confirmed(store, [("cancel_pending_order", CANCEL)], "Yes.")
    call = ToolCall(id="x", name="cancel_pending_order", arguments=CANCEL, requestor="assistant")
    assert (
        guard.evaluate(call, history, enabled=True, conversation_id="b", approvals=store).decision
        == "ALLOW"
    )
    environment.tools.db.orders[SMOKE_ORDER_ID].status = "delivered"  # backend state changed
    decision = guard.evaluate(call, history, enabled=True, conversation_id="b", approvals=store)
    assert (decision.decision, decision.reason_code) == ("BLOCK", "OFFICIAL_PRECONDITION_FAILED")


def test_durable_approval_store_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    environment = get_environment()
    guard = Tau2RetailGuard(environment.get_tools(), policy_version=POLICY_V4)
    store = ApprovalStore("db-down")
    history = confirmed(store, [("cancel_pending_order", CANCEL)], "Yes.")
    call = ToolCall(id="db-down", name="cancel_pending_order", arguments=CANCEL)

    def unavailable(_: list[Any]) -> None:
        raise ConnectionError("approval database unavailable")

    monkeypatch.setattr(store, "sync", unavailable)
    decision = guard.evaluate(
        call, history, enabled=True, conversation_id="db-down", approvals=store
    )
    assert (decision.decision, decision.reason_code) == ("BLOCK", "CONSENT_STATE_UNAVAILABLE")


def test_duplicate_calls_in_one_message_cannot_reuse_one_approval() -> None:
    from dataclasses import replace

    from argus_demo.tau2_adapter import Tau2GuardDecision

    allow = Tau2GuardDecision(
        decision="ALLOW",
        reason_code="CONSENT_VERIFIED_GUARD_CONFIRMATION",
        explanation="",
        action="cancel_pending_order",
        arguments=CANCEL,
        consent={"path": "guard_authored", "approval_id": "a1"},
    )
    out = ArgusTau2RetailAgent._single_use_within_batch([allow, replace(allow)])
    assert [d.decision for d in out] == ["ALLOW", "BLOCK"]
    assert out[1].reason_code == "APPROVAL_ALREADY_CONSUMED"


# ---------------------------------------------------------------- development fixtures


@pytest.mark.parametrize("name", sorted(p.stem for p in FIXTURES.glob("*.json")))
def test_development_fixtures_never_dead_end_under_v4(name: str) -> None:
    """v4 either allows on the fast path or asks one exact confirmation; it never hard-blocks
    a call whose only problem was how the agent worded the consent."""
    fixture = json.loads((FIXTURES / f"{name}.json").read_text())
    assert fixture["provenance"].startswith("DEVELOPMENT")
    environment, status = replay_prefix(fixture["prefix"])
    assert status == "EXACT"
    history = [_tau2_message(m) for m in fixture["prefix"]]
    call = ToolCall(
        id="fx",
        name=fixture["call"]["name"],
        arguments=fixture["call"]["arguments"],
        requestor="assistant",
    )
    guard = Tau2RetailGuard(environment.get_tools(), policy_version=POLICY_V4)
    decision = guard.evaluate(
        call, history, enabled=True, conversation_id="fx", approvals=ApprovalStore("fx")
    )
    assert decision.reason_code in {"CONSENT_VERIFIED_FAST_PATH", "CONFIRMATION_REQUIRED"}


def test_negated_affirmative_never_approves_even_on_the_fast_path() -> None:
    """v2/v3 read "Not sure." as approval (documented, unchanged); v4 must not, including via
    the fast path that reuses v3's detail checks."""
    from argus_demo.consent_v3 import assess_reply_v3

    assert assess_reply_v3("Not sure.").kind == "AFFIRM"  # known v3 behaviour, kept for provenance
    presented = [
        *auth(),
        AssistantMessage(
            role="assistant",
            content=f"I can cancel order {SMOKE_ORDER_ID} with reason 'no longer needed'. Proceed?",
        ),
        UserMessage(role="user", content="Not sure."),
    ]
    assert decide(ApprovalStore("ns"), CANCEL, presented) == "CONFIRMATION_REQUIRED"
    yes = [*presented[:-1], UserMessage(role="user", content="Yes, go ahead.")]
    assert decide(ApprovalStore("ns2"), CANCEL, yes) == "CONSENT_VERIFIED_FAST_PATH"


def test_refusal_of_an_agent_presentation_is_not_re_solicited() -> None:
    presented = [
        *auth(),
        AssistantMessage(
            role="assistant",
            content=f"I can cancel order {SMOKE_ORDER_ID} with reason 'no longer needed'. Proceed?",
        ),
        UserMessage(role="user", content="No, don't do that."),
    ]
    assert decide(ApprovalStore("r"), CANCEL, presented) == "CONSENT_DECLINED"
