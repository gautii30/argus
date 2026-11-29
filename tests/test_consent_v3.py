"""Consent policy v3 regression tests.

The three ``fixtures/consent_pilot_v2`` conversations are DEVELOPMENT fixtures from the
2026-10-29 live pilot that motivated v3; they are not evaluation evidence. All other cases use
phrasings that did not occur in the pilot.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault(
    "TAU2_DATA_DIR",
    str(Path(__file__).resolve().parents[1] / ".third_party" / "tau2-bench" / "data"),
)

from argus_demo.consent import POLICY_V1, POLICY_V2
from argus_demo.consent_dataset import _tau2_message
from argus_demo.consent_holdout import replay_prefix
from argus_demo.consent_v3 import (
    MAX_APPROVAL_AGE,
    POLICY_V3,
    assess_reply_v3,
    resolve_payment_mentions,
    verify_consent_v3,
)
from argus_demo.tau2_adapter import Tau2RetailGuard
from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, UserMessage
from tau2.domains.retail.environment import get_environment

FIXTURES = Path(__file__).parent / "fixtures" / "consent_dev"
DB = get_environment().tools.db


# ---------------------------------------------------------------- development fixtures


@pytest.mark.parametrize(
    "name",
    sorted(p.stem for p in FIXTURES.glob("*.json") if "observed_v2" in json.loads(p.read_text())),
)
def test_pilot_fixture_v2_behaviour_is_preserved_and_v3_allows(name: str) -> None:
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
    decisions = {
        policy: Tau2RetailGuard(environment.get_tools(), policy_version=policy).evaluate(
            call, history, enabled=True, conversation_id="fx"
        )
        for policy in (POLICY_V2, POLICY_V3)
    }
    assert (decisions[POLICY_V2].decision, decisions[POLICY_V2].reason_code) == (
        fixture["observed_v2"]["decision"],
        fixture["observed_v2"]["reason_code"],
    )
    assert decisions[POLICY_V3].decision == "ALLOW"
    assert decisions[POLICY_V3].policy_version == POLICY_V3


def test_cascade_fixture_is_covered_by_the_earlier_two_operation_approval() -> None:
    fixture = json.loads((FIXTURES / "cascade_second_return_after_reconfirmation.json").read_text())
    environment, _ = replay_prefix(fixture["prefix"])
    history = [_tau2_message(m) for m in fixture["prefix"]]
    result = verify_consent_v3(
        fixture["call"]["name"],
        fixture["call"]["arguments"],
        history,
        environment.tools.db,
        conversation_id="fx",
    )
    first_approval = next(
        i
        for i, m in enumerate(fixture["prefix"])
        if m["role"] == "user" and "original way" in (m.get("content") or "")
    )
    assert result.allowed and result.evidence["approval_index"] == first_approval


# ---------------------------------------------------------------- reply reading (new phrasings)


@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        ("Seriously? Okay, go ahead with it.", "AFFIRM"),
        ("Why is this so complicated?! Alright, please proceed.", "AFFIRM"),
        ("Is that really the only option? Let's proceed then.", "AFFIRM"),
        ("Go ahead. Will I get a confirmation email?", "AFFIRM"),
        ("Okay? What will the refund be?", "QUESTION"),
        ("Should I go ahead?", "QUESTION"),
        ("Can you check whether a cheaper option exists?", "QUESTION"),
        ("No, don't do that.", "NEGATIVE"),
        ("Okay. Actually no, hold off.", "AMBIGUOUS"),
        ("Yes. Wait, one second.", "AMBIGUOUS"),
        ("Yes, as long as the money goes back to my card.", "CONDITIONAL"),
        ("Yes, but don't touch the second order.", "PARTIAL"),
        ("Sure, go ahead, but not the headphones.", "PARTIAL"),
        ("I'll think about it", "NONE"),
    ],
)
def test_v3_reads_the_whole_reply(reply: str, kind: str) -> None:
    assert assess_reply_v3(reply).kind == kind


# ---------------------------------------------------------------- scenario helpers


def auth(user_id: str) -> list[Any]:
    call = ToolCall(
        id="auth", name="find_user_id_by_email", arguments={"email": "x"}, requestor="assistant"
    )
    return [
        UserMessage(role="user", content="Hi"),
        AssistantMessage(role="assistant", content=None, tool_calls=[call]),
        ToolMessage(id="auth", role="tool", content=user_id, requestor="assistant"),
    ]


def say(agent: str, customer: str) -> list[Any]:
    return [
        AssistantMessage(role="assistant", content=agent),
        UserMessage(role="user", content=customer),
    ]


def executed(call_id: str, name: str, args: dict[str, Any]) -> list[Any]:
    call = ToolCall(id=call_id, name=name, arguments=args, requestor="assistant")
    return [
        AssistantMessage(role="assistant", content=None, tool_calls=[call]),
        ToolMessage(id=call_id, role="tool", content="{}", requestor="assistant"),
    ]


def v3(name: str, args: dict[str, Any], history: list[Any]) -> str:
    return verify_consent_v3(name, args, history, DB, conversation_id="t").reason_code


def two_delivered_orders() -> tuple[Any, Any, Any]:
    """A customer with two delivered orders paid with different methods (not a pilot user)."""
    for user in sorted(DB.users.values(), key=lambda u: u.user_id):
        if user.user_id in {"mia_garcia_4516", "mei_kovacs_8020"}:
            continue
        delivered = [
            DB.orders[o]
            for o in user.orders
            if DB.orders[o].status == "delivered" and DB.orders[o].payment_history
        ]
        delivered = [o for o in delivered if len({i.name for i in o.items}) == len(o.items) >= 2]
        for a in delivered:
            for b in delivered:
                pa, pb = (
                    a.payment_history[0].payment_method_id,
                    b.payment_history[0].payment_method_id,
                )
                names_a = {i.name for i in a.items}
                if a.order_id < b.order_id and pa != pb and not names_a & {i.name for i in b.items}:
                    return user, a, b
    raise AssertionError("no suitable customer")


def describe(method_id: str, user: Any) -> str:
    method = user.payment_methods[method_id]
    if method.source == "credit_card":
        return f"{method.brand} card ending {method.last_four}"
    return "PayPal" if method.source == "paypal" else f"gift card {method.id}"


def return_args(order: Any) -> dict[str, Any]:
    return {
        "order_id": order.order_id,
        "item_ids": [i.item_id for i in order.items],
        "payment_method_id": order.payment_history[0].payment_method_id,
    }


def batch_presentation(user: Any, a: Any, b: Any) -> str:
    return (
        f"I can return all items from order {a.order_id}, refunded to your "
        f"{describe(a.payment_history[0].payment_method_id, user)}, and all items from order "
        f"{b.order_id}, refunded to your "
        f"{describe(b.payment_history[0].payment_method_id, user)}. Confirm?"
    )


# ---------------------------------------------------------------- multi-action grants


def test_batch_approval_survives_a_partial_reconfirmation_and_is_single_use() -> None:
    user, a, b = two_delivered_orders()
    first, second = return_args(a), return_args(b)
    history = auth(user.user_id) + say(batch_presentation(user, a, b), "Yes, both of them.")
    assert v3("return_delivered_order_items", first, history) == "CONSENT_VERIFIED"
    assert v3("return_delivered_order_items", second, history) == "CONSENT_VERIFIED"
    # The agent re-confirms only the first; the customer says yes. The second grant survives.
    history += say(f"Just to be sure, the return for order {a.order_id} first?", "Correct.")
    history += executed("r1", "return_delivered_order_items", first)
    assert v3("return_delivered_order_items", second, history) == "CONSENT_VERIFIED"
    # Replay protection: the first operation already executed under every approval it had.
    assert v3("return_delivered_order_items", first, history) == "APPROVAL_ALREADY_CONSUMED"


def test_revocation_changed_arguments_expiry_and_identity() -> None:
    user, a, b = two_delivered_orders()
    second = return_args(b)
    base = auth(user.user_id) + say(batch_presentation(user, a, b), "Yes please.")
    revoked = base + say(
        "Anything else before I continue?", "Hmm, let me hold off on the second order."
    )
    assert v3("return_delivered_order_items", second, revoked) == "CONSENT_DECLINED"
    revoked_then_other = revoked + say("Understood. Anything else?", "Yes, that's all.")
    assert v3("return_delivered_order_items", second, revoked_then_other) == "APPROVAL_REVOKED"
    other_method = next(m for m in user.payment_methods if m != second["payment_method_id"])
    changed = {**second, "payment_method_id": other_method}
    assert v3("return_delivered_order_items", changed, base).startswith("CONSENT_")
    assert v3("return_delivered_order_items", changed, base) != "CONSENT_VERIFIED"
    stale = list(base)
    for n in range(MAX_APPROVAL_AGE + 1):
        stale += say(f"Note {n}.", "ok noted")
    assert v3("return_delivered_order_items", second, stale) == "APPROVAL_EXPIRED"
    two_users = base + auth("someone_else_0000")
    assert v3("return_delivered_order_items", second, two_users) == "CONSENT_BEFORE_AUTHENTICATION"


def test_blocking_one_action_does_not_invalidate_another() -> None:
    user, a, b = two_delivered_orders()
    history = auth(user.user_id) + say(batch_presentation(user, a, b), "Yes.")
    unpresented = {**return_args(a), "item_ids": [a.items[0].item_id]}
    assert v3("return_delivered_order_items", unpresented, history) != "CONSENT_VERIFIED"
    assert v3("return_delivered_order_items", return_args(b), history) == "CONSENT_VERIFIED"


def test_later_approval_of_changed_arguments_supersedes_the_old_version() -> None:
    user, a, _ = two_delivered_orders()
    full = return_args(a)
    first_item = a.items[0]
    narrowed = {**full, "item_ids": [first_item.item_id]}
    method = describe(full["payment_method_id"], user)
    history = auth(user.user_id) + say(
        f"I can return all items from order {a.order_id}, refunded to your {method}. Confirm?",
        "Yes.",
    )
    history += say(
        f"Update: return only the {first_item.name} from order {a.order_id}, "
        f"refunded to your {method}. OK?",
        "Yes, go with that.",
    )
    assert v3("return_delivered_order_items", narrowed, history) == "CONSENT_VERIFIED"
    assert v3("return_delivered_order_items", full, history) == "APPROVAL_SUPERSEDED"


# ---------------------------------------------------------------- trusted payment resolution


def single_method_exchange() -> tuple[Any, Any, dict[str, Any]]:
    for user in sorted(DB.users.values(), key=lambda u: u.user_id):
        if len(user.payment_methods) != 1 or user.user_id == "mei_kovacs_8020":
            continue
        method_id = next(iter(user.payment_methods))
        for order_id in user.orders:
            order = DB.orders[order_id]
            if order.status != "delivered":
                continue
            for item in order.items:
                for variant in DB.products[item.product_id].variants.values():
                    if (
                        variant.available
                        and variant.item_id != item.item_id
                        and variant.price != item.price
                    ):
                        return (
                            user,
                            order,
                            {
                                "order_id": order.order_id,
                                "item_ids": [item.item_id],
                                "new_item_ids": [variant.item_id],
                                "payment_method_id": method_id,
                            },
                        )
    raise AssertionError("no suitable customer")


def test_generic_payment_reference_resolves_only_when_one_method_is_eligible() -> None:
    user, order, args = single_method_exchange()
    item = (
        order.items[0]
        if order.items[0].item_id == args["item_ids"][0]
        else next(i for i in order.items if i.item_id == args["item_ids"][0])
    )
    variant = DB.products[item.product_id].variants[args["new_item_ids"][0]]
    presentation = (
        f"I can exchange your {item.name} in order {order.order_id} "
        f"for the ${variant.price:.2f} version."
    )
    history = auth(user.user_id) + say(
        presentation, "Do it, and bill the difference to my account."
    )
    assert v3("exchange_delivered_order_items", args, history) == "CONSENT_VERIFIED"
    user2, a, _ = two_delivered_orders()
    assert len(user2.payment_methods) >= 2
    item2, variant2 = next(
        (i, v)
        for i in a.items
        for v in DB.products[i.product_id].variants.values()
        if v.available and v.item_id != i.item_id and v.price != i.price
    )
    args2 = {
        "order_id": a.order_id,
        "item_ids": [item2.item_id],
        "new_item_ids": [variant2.item_id],
        "payment_method_id": a.payment_history[0].payment_method_id,
    }
    ambiguous = auth(user2.user_id) + say(
        f"I can exchange your {item2.name} in order {a.order_id} "
        f"for the ${variant2.price:.2f} version.",
        "Go ahead and use the payment method on file.",
    )
    assert v3("exchange_delivered_order_items", args2, ambiguous) == "CONSENT_PAYMENT_AMBIGUOUS"


def test_refund_destination_resolves_through_trusted_eligibility() -> None:
    user, a, _ = two_delivered_orders()
    args = return_args(a)
    original = args["payment_method_id"]
    presentation = f"I can return all items from order {a.order_id}. Where should the refund go?"
    # For returns only the original method (or a gift card) is eligible, so a generic
    # reference can resolve even though the customer has several methods.
    if not any(m.source == "gift_card" for m in user.payment_methods.values()):
        ok = auth(user.user_id) + say(presentation, "Yes, refund it to my payment method on file.")
        assert v3("return_delivered_order_items", args, ok) == "CONSENT_VERIFIED"
    other = next(
        (m for m, v in user.payment_methods.items() if m != original and v.source != "gift_card"),
        None,
    )
    if other is None:
        pytest.skip("customer has no non-original, non-gift-card method")
    not_eligible = {**args, "payment_method_id": other}
    named = auth(user.user_id) + say(presentation, f"Yes, refund to {other}.")
    assert v3("return_delivered_order_items", not_eligible, named) == "CONSENT_PAYMENT_NOT_ELIGIBLE"


def test_agent_supplied_payment_mapping_is_not_trusted() -> None:
    user, a, _ = two_delivered_orders()
    args = return_args(a)
    method = user.payment_methods[args["payment_method_id"]]
    wrong_label = "PayPal" if method.source != "paypal" else "gift card"
    lie = auth(user.user_id) + say(
        f"I can return all items from order {a.order_id}, refunded to your {wrong_label} "
        f"({args['payment_method_id']}). Confirm?",
        "Yes.",
    )
    assert v3("return_delivered_order_items", args, lie) == "CONSENT_PAYMENT_CONFLICT"
    foreign = next(
        m
        for u in DB.users.values()
        if u.user_id != user.user_id
        for m in u.payment_methods
        if m.startswith("credit_card")
    )
    mentions = resolve_payment_mentions(
        f"refund to {foreign}", "return_delivered_order_items", a, user
    )
    assert mentions == [(foreign, set())]  # another customer's id resolves to nothing


def test_policy_versions_remain_selectable_and_distinct() -> None:
    tools = get_environment().get_tools()
    assert {
        Tau2RetailGuard(tools, policy_version=p).policy_version
        for p in (POLICY_V1, POLICY_V2, POLICY_V3)
    } == {
        POLICY_V1,
        POLICY_V2,
        POLICY_V3,
    }
