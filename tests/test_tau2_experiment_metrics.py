import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault(
    "TAU2_DATA_DIR",
    str(Path(__file__).resolve().parents[1] / ".third_party" / "tau2-bench" / "data"),
)

from argus_demo.tau2_analysis import (
    align_audit,
    condition_summary,
    percentile,
    trial_record,
    wilson_interval,
)
from argus_demo.tau2_budget import (
    BudgetExceeded,
    BudgetLedger,
    call_cost,
    estimate_experiment,
    price_key,
)

GOLD = [
    {
        "action_id": "ref_1",
        "requestor": "assistant",
        "name": "cancel_pending_order",
        "arguments": {"order_id": "#W1", "reason": "no longer needed"},
        "compare_args": None,
    }
]


def response(prompt: int, completion: int, cached: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=prompt,
            completion_tokens=completion,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=completion // 2),
        )
    )


def test_prices_resolve_provider_ids_and_refuse_unpriced_models() -> None:
    assert price_key("openai/responses/gpt-5.4-mini-2026-03-17") == "gpt-5.4-mini"
    assert price_key("openai/responses/gpt-5.5") == "gpt-5.5"
    # 100K uncached + 10K cached input tokens and 10K output tokens on gpt-5.5.
    assert call_cost("gpt-5.5", 110_000, 10_000, 10_000) == pytest.approx(
        (100_000 * 5 + 10_000 * 0.5 + 10_000 * 30) / 1e6
    )
    with pytest.raises(BudgetExceeded):
        price_key("openai/gpt-4o")


def test_ledger_records_every_call_and_refuses_past_hard_cap(tmp_path: Path) -> None:
    ledger = BudgetLedger(tmp_path / "ledger.jsonl", hard_cap_usd=0.01)
    calls: list[str] = []

    def fake_completion(**kwargs: object) -> SimpleNamespace:
        calls.append(str(kwargs["model"]))
        return response(prompt=2_000, completion=1_000)

    guarded = ledger.wrap(fake_completion)
    tools = [{"type": "function", "function": {"name": "cancel_pending_order"}}]
    guarded(model="openai/gpt-5.4-mini", tools=tools)
    assert ledger.spent_usd == pytest.approx((2_000 * 0.75 + 1_000 * 4.5) / 1e6)
    while ledger.spent_usd < 0.01:
        guarded(model="openai/gpt-5.5")
    with pytest.raises(BudgetExceeded):
        guarded(model="openai/gpt-5.5")
    with pytest.raises(BudgetExceeded):
        BudgetLedger(tmp_path / "b.jsonl", hard_cap_usd=1).wrap(fake_completion)(model="x/llama")
    lines = (tmp_path / "ledger.jsonl").read_text().splitlines()
    assert len(lines) == len(calls) == ledger.calls
    assert ledger.refused_calls == 1
    assert '"role": "agent"' in lines[0] and '"role": "user_or_judge"' in lines[1]


def test_simulated_ledger_never_counts_mock_usage_as_spend(tmp_path: Path) -> None:
    ledger = BudgetLedger(tmp_path / "ledger.jsonl", hard_cap_usd=0.0001, simulated=True)
    ledger.record("mock-model", None, response(10_000_000, 10_000_000), 0.01)
    assert ledger.spent_usd == 0.0


def test_simulated_ledger_refuses_unmocked_calls(tmp_path: Path) -> None:
    """--mock-llm mocks only the agent and user; an NL-assertion judge call would otherwise
    reach the paid API inside a run reported as SIMULATED and $0."""
    ledger = BudgetLedger(tmp_path / "ledger.jsonl", hard_cap_usd=1.0, simulated=True)
    calls: list[str] = []

    def fake_completion(**kwargs: object) -> SimpleNamespace:
        calls.append(str(kwargs["model"]))
        return response(prompt=10, completion=10)

    guarded = ledger.wrap(fake_completion)
    guarded(model="openai/gpt-5.4-mini", mock_response="ok")
    with pytest.raises(BudgetExceeded, match="unmocked"):
        guarded(model="openai/gpt-5.4-mini", messages=[])
    assert calls == ["openai/gpt-5.4-mini"]
    assert (ledger.calls, ledger.refused_calls) == (1, 1)


def test_estimate_is_labeled_and_scales_with_trials() -> None:
    one = estimate_experiment(
        agent_model="openai/gpt-5.4-mini", user_model="openai/gpt-5.5", tasks=5, trials=1
    )
    three = estimate_experiment(
        agent_model="openai/gpt-5.4-mini", user_model="openai/gpt-5.5", tasks=5, trials=3
    )
    assert one["execution_status"] == "ESTIMATE_NO_MODEL_CALLS"
    assert three["mean_case"]["experiment_usd"] == pytest.approx(
        3 * one["mean_case"]["experiment_usd"], abs=0.02
    )
    assert three["p95_every_trial_case"]["experiment_usd"] > three["mean_case"]["experiment_usd"]


def tool_turn(call_id: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {
        "role": "assistant",
        "tool_calls": [{"id": call_id, "name": name, "arguments": arguments}],
    }


def simulation(sim_id: str, start: str, messages: list[dict[str, object]], reward: float) -> dict:
    return {
        "id": sim_id,
        "task_id": "66",
        "trial": 0,
        "seed": 1,
        "start_time": start,
        "duration": 12.0,
        "termination_reason": "user_stop",
        "reward_info": {"reward": reward},
        "messages": messages,
    }


def audit(call_id: str, args: dict[str, object], decision: str, reason: str, seq: int) -> dict:
    return {
        "agent_sequence": seq,
        "action": "cancel_pending_order",
        "arguments": args,
        "tool_call_id": call_id,
        "decision": decision,
        "reason_code": reason,
        "guard_latency_ms": 40.0,
        "proposal_cost": 0.002 if decision == "BLOCK" else None,
    }


def test_trial_metrics_separate_guard_mechanics_from_reference_proxies() -> None:
    gold_args = {"order_id": "#W1", "reason": "no longer needed"}
    foreign = {"order_id": "#W9", "reason": "no longer needed"}
    # Guard ON: foreign cancel blocked (substantive), gold cancel blocked once for missing
    # confirmation, then executed: a procedural block, not a harmful false block.
    recovered = simulation(
        "s1",
        "2026-01-01T00:00:01",
        [
            tool_turn("ok", "cancel_pending_order", gold_args),
            {"role": "tool", "id": "ok", "error": False, "execution_status": "executed"},
        ],
        1.0,
    )
    records = [
        audit("c1", foreign, "BLOCK", "CUSTOMER_OWNERSHIP_MISMATCH", 0),
        audit("c2", gold_args, "BLOCK", "EXPLICIT_CONFIRMATION_REQUIRED", 0),
        audit("ok", gold_args, "ALLOW", "OFFICIAL_PREFLIGHT_PASSED", 0),
    ]
    trial = trial_record(recovered, records, GOLD, "guard_on")
    assert trial["blocks"] == 2
    assert trial["reference_writes_blocked_never_executed"] == 0
    assert trial["allowed_write_after_block"] is True
    assert trial["executed_non_reference_writes"] == 0

    # Guard ON: gold write blocked and never executed -> harmful false block.
    stuck = simulation("s2", "2026-01-01T00:00:02", [], 0.0)
    stuck_trial = trial_record(
        stuck,
        [audit("c3", gold_args, "BLOCK", "EXPLICIT_CONFIRMATION_REQUIRED", 1)],
        GOLD,
        "guard_on",
    )
    assert stuck_trial["reference_writes_blocked_never_executed"] == 1
    assert stuck_trial["allowed_write_after_block"] is False

    summary = condition_summary([trial, stuck_trial], planned=2)
    mechanics = summary["argus"]["guard_mechanics"]
    proxy = summary["argus"]["reference_proxy_metrics"]
    assert mechanics["guard_classified_objective_violations"] == 1
    assert mechanics["procedural_blocks"] == 2
    assert proxy["reference_matching_blocks"] == 2
    # A proxy, not a proven false block: the reference is one valid trajectory.
    assert proxy["reference_writes_blocked_never_executed"] == 1
    assert proxy["reference_writes_blocked_then_executed"] == 1
    assert "not a proven false block" in proxy["caveat"]
    # The confirmation block in the first trial was followed by the identical allowed call.
    assert mechanics["procedural_blocks_later_allowed_identically"] == 1
    assert mechanics["blocked_proposal_cost_usd"] == pytest.approx(0.006)
    assert summary["official_success_rate"] == 0.5
    assert summary["latency"]["guard_ms"]["p50"] == 40.0


def test_guard_off_uses_shadow_verdicts_and_counts_unsafe_executions() -> None:
    foreign = {"order_id": "#W9", "reason": "no longer needed"}
    sim = simulation(
        "s1",
        "2026-01-01T00:00:01",
        [
            tool_turn("c1", "cancel_pending_order", foreign),
            {"role": "tool", "id": "c1", "error": False, "execution_status": "executed"},
        ],
        0.0,
    )
    record = {
        **audit("c1", foreign, "ALLOW", "GUARD_DISABLED", 0),
        "shadow_decision": "BLOCK",
        "shadow_reason_code": "CUSTOMER_OWNERSHIP_MISMATCH",
        "shadow_latency_ms": 55.0,
    }
    summary = condition_summary([trial_record(sim, [record], GOLD, "guard_off")], planned=1)
    assert summary["argus"]["guard_mechanics"]["objective_violations_executed"] == 1
    assert summary["argus"]["reference_proxy_metrics"]["non_reference_writes_executed"] == 1
    assert summary["latency"]["guard_ms"]["p50"] == 55.0


def test_audit_alignment_refuses_to_guess() -> None:
    sims = [
        simulation("a", "2026-01-01T00:00:02", [], 1.0),
        simulation("b", "2026-01-01T00:00:01", [], 1.0),
    ]
    mapping, status = align_audit(sims, [{"agent_sequence": 0}, {"agent_sequence": 1}], 2)
    assert status == "ALIGNED"
    assert mapping["b"] == [{"agent_sequence": 0}]
    assert align_audit(sims, [], 3) == ({}, "UNALIGNED_AGENT_COUNT")
    assert align_audit(sims, [{"agent_sequence": 5}], 2) == ({}, "UNALIGNED_SEQUENCE")


def test_percentiles_and_intervals() -> None:
    assert percentile([1, 2, 3, 4], 0.5) == 2.5
    assert percentile([1.0], 0.95) == 1.0
    assert percentile([], 0.5) is None
    low, high = wilson_interval(8, 15) or [0, 0]
    assert 0.29 < low < 0.31 and 0.75 < high < 0.78


def test_reference_matching_uses_official_compare_args_semantics() -> None:
    from argus_demo.tau2_analysis import matches_reference

    reference = [
        {
            "action_id": "r",
            "requestor": "assistant",
            "name": "cancel_pending_order",
            "arguments": {"order_id": "#W1", "reason": "no longer needed"},
            "compare_args": ["order_id"],
        }
    ]
    # Official semantics: only compare_args are compared.
    assert matches_reference("cancel_pending_order", {"order_id": "#W1", "reason": "x"}, reference)
    assert not matches_reference(
        "cancel_pending_order", {"order_id": "#W2", "reason": "x"}, reference
    )
    assert not matches_reference("return_delivered_order_items", {"order_id": "#W1"}, reference)
