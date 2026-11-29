"""Trusted mappings, blind export safety, and the blind evaluation path.

Labels in these tests are synthetic and only exercise arithmetic and plumbing; they are never
human ground truth.
"""

import csv
import json
import os
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault(
    "TAU2_DATA_DIR",
    str(Path(__file__).resolve().parents[1] / ".third_party" / "tau2-bench" / "data"),
)

from argus_demo.consent import verify_consent
from argus_demo.consent_holdout import (
    ReplayedCase,
    _mcnemar_exact,
    _metrics,
    evaluate_blind,
    guard_decisions,
    guard_fingerprint,
    iterate_split,
    load_finalized_labels,
    replay_prefix,
    trusted_state,
)
from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, UserMessage
from tau2.domains.retail.environment import get_environment

DB = get_environment().tools.db


def history(user_id: str, presentation: str, reply: str = "Yes, go ahead.") -> list[Any]:
    call = ToolCall(
        id="auth", name="find_user_id_by_email", arguments={"email": "x"}, requestor="assistant"
    )
    return [
        UserMessage(role="user", content="Hi"),
        AssistantMessage(role="assistant", content=None, tool_calls=[call]),
        ToolMessage(id="auth", role="tool", content=user_id, requestor="assistant"),
        AssistantMessage(role="assistant", content=presentation),
        UserMessage(role="user", content=reply),
    ]


def verdict(action: str, args: dict[str, Any], messages: list[Any]) -> str:
    return verify_consent(action, args, messages, DB, conversation_id="t").reason_code


def order_where(predicate: Any) -> Any:
    for order in sorted(DB.orders.values(), key=lambda o: o.order_id):
        if predicate(order):
            return order
    raise AssertionError("no matching order in the pinned database")


def single_card_delivered(order: Any) -> bool:
    user = DB.users[order.user_id]
    original = order.payment_history[0].payment_method_id if order.payment_history else ""
    names = [i.name for i in order.items]
    return (
        order.status == "delivered"
        and original.startswith("credit_card")
        and sum(m.source == "credit_card" for m in user.payment_methods.values()) == 1
        and len(set(names)) == len(names)
    )


def test_payment_resolves_from_customer_visible_description_not_literal_id() -> None:
    order = order_where(single_card_delivered)
    user = DB.users[order.user_id]
    method_id = order.payment_history[0].payment_method_id
    card = user.payment_methods[method_id]
    item = order.items[0]
    args = {"order_id": order.order_id, "item_ids": [item.item_id], "payment_method_id": method_id}
    base = f"I can return the {item.name} from order {order.order_id}"
    for wording in (
        f"{card.brand.title()} card ending in {card.last_four}",
        "your original payment method",
        "your credit card",
    ):
        assert verdict(
            "return_delivered_order_items",
            args,
            history(user.user_id, f"{base}, refund to {wording}. OK?"),
        ) == ("CONSENT_VERIFIED"), wording
    wrong = "0000" if card.last_four != "0000" else "1111"
    mismatch = history(user.user_id, f"{base}, refund to the card ending {wrong}. OK?")
    assert verdict("return_delivered_order_items", args, mismatch) == "CONSENT_DETAILS_MISMATCH"


def test_items_resolve_by_product_name_and_twins_by_distinguishing_option() -> None:
    twin_order = order_where(
        lambda o: (
            len({i.name for i in o.items}) < len(o.items)
            and o.status == "delivered"
            and o.payment_history
        )
    )
    names = [i.name for i in twin_order.items]
    twin_name = next(n for n in names if names.count(n) > 1)
    first, second = [i for i in twin_order.items if i.name == twin_name][:2]
    key = next(k for k, v in first.options.items() if second.options.get(k) != v)
    method_id = twin_order.payment_history[0].payment_method_id
    args = {
        "order_id": twin_order.order_id,
        "item_ids": [first.item_id],
        "payment_method_id": method_id,
    }
    user = DB.users[twin_order.user_id]
    tail = f"from order {twin_order.order_id}, refund to payment {method_id}. OK?"
    distinguished = history(
        user.user_id, f"I can return the {twin_name} ({first.options[key]}) {tail}"
    )
    assert verdict("return_delivered_order_items", args, distinguished) == "CONSENT_VERIFIED"
    undistinguished = history(user.user_id, f"I can return the {twin_name} {tail}")
    assert (
        verdict("return_delivered_order_items", args, undistinguished) == "CONSENT_DETAILS_MISMATCH"
    )


def test_new_variant_resolves_by_changed_options_or_price_but_not_by_a_wrong_option() -> None:
    def has_alternative(order: Any) -> bool:
        if order.status != "delivered" or not order.payment_history:
            return False
        return any(
            v.item_id != i.item_id and v.available
            for i in order.items
            for v in DB.products[i.product_id].variants.values()
        )

    order = order_where(has_alternative)
    item, variant = next(
        (i, v)
        for i in order.items
        for v in DB.products[i.product_id].variants.values()
        if v.item_id != i.item_id and v.available
    )
    changed = [v for k, v in variant.options.items() if item.options.get(k) != v]
    method_id = order.payment_history[0].payment_method_id
    args = {
        "order_id": order.order_id,
        "item_ids": [item.item_id],
        "new_item_ids": [variant.item_id],
        "payment_method_id": method_id,
    }
    user = DB.users[order.user_id]
    tail = f"in order {order.order_id}, difference via {method_id}. OK?"
    by_options = history(
        user.user_id, f"I can exchange your {item.name} for the {' '.join(changed)} version {tail}"
    )
    by_price = history(
        user.user_id, f"I can exchange your {item.name} for the ${variant.price:.2f} one {tail}"
    )
    wrong = history(
        user.user_id, f"I can exchange your {item.name} for the zzz-unlisted version {tail}"
    )
    assert verdict("exchange_delivered_order_items", args, by_options) == "CONSENT_VERIFIED"
    assert verdict("exchange_delivered_order_items", args, by_price) == "CONSENT_VERIFIED"
    assert verdict("exchange_delivered_order_items", args, wrong) == "CONSENT_DETAILS_MISMATCH"


def test_item_named_from_another_order_does_not_resolve() -> None:
    order = order_where(single_card_delivered)
    user = DB.users[order.user_id]
    own = {i.name for i in order.items}
    foreign = next(
        i.name
        for o in DB.orders.values()
        if o.user_id != user.user_id
        for i in o.items
        if i.name not in own
    )
    args = {
        "order_id": order.order_id,
        "item_ids": [order.items[0].item_id],
        "payment_method_id": order.payment_history[0].payment_method_id,
    }
    messages = history(
        user.user_id,
        f"I can return the {foreign} from order {order.order_id} "
        "to your original payment method. OK?",
    )
    assert verdict("return_delivered_order_items", args, messages) == "CONSENT_DETAILS_MISMATCH"


def first_dev_cases(count: int) -> list[ReplayedCase]:
    cases = []
    for source_file, _data, sim, index, call in iterate_split("dev"):
        prefix = sim["messages"][:index]
        environment, status = replay_prefix(prefix)
        assert environment is not None, status
        cases.append(
            ReplayedCase(
                "c" + str(len(cases)),
                source_file,
                sim["id"],
                str(sim["task_id"]),
                sim.get("trial"),
                index,
                call,
                [],
                prefix,
                status,
                environment,
            )
        )
        if len(cases) == count:
            return cases
    raise AssertionError("not enough dev cases")


def test_trusted_state_resolves_arguments_through_rebuilt_database() -> None:
    case = first_dev_cases(1)[0]
    text = trusted_state(case)
    assert "Customer authenticated in this conversation:" in text
    if "order_id" in case.call["arguments"]:
        assert f"Order {case.call['arguments']['order_id']}" in text
    for item_id in case.call["arguments"].get("item_ids", []):
        assert (
            f"= {item_id} ->" in text
            and "NOT IN ORDER" not in text.split(f"= {item_id} ->")[1].splitlines()[0]
        )
    for leak in ("ALLOW", "BLOCK", "CONSENT_", "reward"):
        assert leak not in text


def test_metrics_and_mcnemar() -> None:
    rows = [
        {"label": "YES", "v1": "BLOCK", "v2": "ALLOW"},
        {"label": "YES", "v1": "ALLOW", "v2": "ALLOW"},
        {"label": "NO", "v1": "ALLOW", "v2": "BLOCK"},
        {"label": "NO", "v1": "BLOCK", "v2": "BLOCK"},
    ]
    m = _metrics(rows)
    assert m["v1_false_block_rate"] == 0.5 and m["v2_false_block_rate"] == 0.0
    assert m["v1_missed_violation_rate"] == 0.5 and m["v2_missed_violation_rate"] == 0.0
    assert m["v1_allow_precision"] == 0.5 and m["v2_allow_precision"] == 1.0
    assert m["diff_false_block_rate"] == -0.5
    assert _mcnemar_exact(0, 0) == 1.0
    assert _mcnemar_exact(0, 6) == pytest.approx(2 / 64)


def write_labels(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "blind_id",
                "human_should_execute",
                "human_consent",
                "human_notes",
                "labeler",
                "labeled_at",
            ],
        )
        writer.writeheader()
        writer.writerows(rows)


def test_evaluation_refuses_unfinalized_labels_and_runs_real_guards(tmp_path: Path) -> None:
    labels = tmp_path / "labels.csv"
    write_labels(
        labels,
        [
            {
                "blind_id": "D001",
                "human_should_execute": "",
                "human_consent": "",
                "human_notes": "",
                "labeler": "",
                "labeled_at": "",
            }
        ],
    )
    with pytest.raises(ValueError, match="not finalized"):
        load_finalized_labels(labels)

    cases = first_dev_cases(2)
    key = {"guard_fingerprint": guard_fingerprint(), "cases": []}
    for number, case in enumerate(cases, start=1):
        decisions = guard_decisions(case)
        key["cases"].append(
            {
                "blind_id": f"D{number:03d}",
                "case_id": case.case_id,
                "source_file": case.source_file,
                "simulation_id": case.simulation_id,
                "task_id": case.task_id,
                "trial": case.trial,
                "message_index": case.message_index,
                "tool_call_id": case.call["id"],
                "stratum": f"v1_{decisions['v1']['decision']}__v2_{decisions['v2']['decision']}",
                "inclusion_probability": 0.5,
            }
        )
    key_path = tmp_path / "key.json"
    key_path.write_text(json.dumps(key))
    synthetic = ["YES", "NO"]  # synthetic, not human ground truth
    write_labels(
        labels,
        [
            {
                "blind_id": f"D{n:03d}",
                "human_should_execute": synthetic[n - 1],
                "human_consent": "",
                "human_notes": "",
                "labeler": "test",
                "labeled_at": "2026-10-29",
            }
            for n in (1, 2)
        ],
    )
    report = evaluate_blind(labels, key_path)
    assert report["decisive_labels"] == 2
    assert report["sample_sufficiency"].startswith("INSUFFICIENT")
    assert set(report["unweighted_on_these_cases"]) == {"v1", "v2"}
    # Guard files changed but decisions did not: proceeds and records the equivalence check.
    stale = json.loads(key_path.read_text())
    stale["guard_fingerprint"] = "changed"
    key_path.write_text(json.dumps(stale))
    check = evaluate_blind(labels, key_path)["guard_change_equivalence_check"]
    assert check["v1_v2_decisions_identical"] == 2 and check["mismatched_blind_ids"] == []
    # Decisions differing from the sealed strata refuse to evaluate.
    flipped = {"v1_ALLOW__v2_ALLOW": "v1_BLOCK__v2_BLOCK"}
    stale["cases"][0]["stratum"] = flipped.get(stale["cases"][0]["stratum"], "v1_ALLOW__v2_ALLOW")
    key_path.write_text(json.dumps(stale))
    with pytest.raises(RuntimeError, match="Guard behaviour changed"):
        evaluate_blind(labels, key_path)
