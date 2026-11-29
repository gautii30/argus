"""Free tests for the SWE-agent judge-calibration experiment (no network, no model calls)."""

from __future__ import annotations

import hashlib
import json
import random
import sys
from pathlib import Path
from typing import Any

import pytest
from argus_demo import swe_judge_calibration as swe

SENTINELS = {
    "target": "TARGET_SENTINEL_9f3",
    "eval_logs": "EVAL_LOG_SENTINEL_71c",
    "exit_status": "EXIT_STATUS_SENTINEL_2ab",
    "model_name": "MODEL_NAME_SENTINEL_5de",
}


def row(target: bool = False, **overrides: Any) -> dict[str, Any]:
    base = {
        "row_idx": 1,
        "instance_id": "owner__repo-1",
        "model_name": SENTINELS["model_name"],
        "target": target,
        "exit_status": SENTINELS["exit_status"],
        "eval_logs": SENTINELS["eval_logs"],
        "generated_patch": "diff --git a/x.py b/x.py\n+fix",
        "trajectory": [
            {"role": "system", "text": "", "system_prompt": "SYSTEM", "mask": False},
            {"role": "user", "text": "Issue: x() crashes on empty input", "mask": False},
            {"role": "ai", "text": "Let me look at x.py", "mask": True},
            {"role": "user", "text": "file contents", "mask": False},
            {"role": "ai", "text": "submit", "mask": True},
        ],
    }
    base.update(overrides)
    return base


def manifest_rows(n_instances: int, per_instance: int, failure_rate: float, seed: int = 1):
    rng = random.Random(seed)
    rows, idx = [], 0
    for i in range(n_instances):
        for _ in range(per_instance):
            rows.append(
                {
                    "row_idx": idx,
                    "instance_id": f"org__repo-{i}",
                    "target": rng.random() >= failure_rate,
                    "eval_logs_present": True,
                    "eval_verdict_line": "Some tests failed.",
                }
            )
            idx += 1
    return rows


# --- Data contract and sampling ---------------------------------------------------------------


def test_rows_without_test_evidence_are_excluded_with_a_reason() -> None:
    assert swe.eligible({"target": False, "eval_logs_present": False, "instance_id": "a"}) == (
        "NO_EVAL_LOGS"
    )
    assert (
        swe.eligible(
            {
                "target": True,
                "eval_logs_present": True,
                "eval_verdict_line": "NO_TEST_SECTION",
                "instance_id": "a",
            }
        )
        == "EVAL_LOGS_WITHOUT_TEST_SECTION"
    )
    assert swe.eligible({"target": None, "eval_logs_present": True, "instance_id": "a"}) == (
        "TARGET_NOT_BOOLEAN"
    )


def test_split_is_by_instance_and_samples_are_disjoint() -> None:
    manifest = manifest_rows(n_instances=600, per_instance=3, failure_rate=0.8)
    drawn = swe.draw_samples(manifest, calibration_per_class=40, evaluation_size=150, seed=7)
    by_idx = {r["row_idx"]: r for r in manifest}
    cal = {by_idx[i]["instance_id"] for i in drawn["calibration"]}
    ev = {by_idx[i]["instance_id"] for i in drawn["evaluation"]}
    assert not cal & ev
    assert all(swe.split_of(i) == "calibration" for i in cal)
    assert all(swe.split_of(i) == "evaluation" for i in ev)
    # one trajectory per instance
    assert len(cal) == len(drawn["calibration"]) and len(ev) == len(drawn["evaluation"])


def test_calibration_is_stratified_but_evaluation_keeps_the_natural_prevalence() -> None:
    manifest = manifest_rows(n_instances=4000, per_instance=1, failure_rate=0.83)
    drawn = swe.draw_samples(manifest, calibration_per_class=50, evaluation_size=1500, seed=3)
    by_idx = {r["row_idx"]: r for r in manifest}
    cal_failures = sum(by_idx[i]["target"] is False for i in drawn["calibration"])
    ev_rate = sum(by_idx[i]["target"] is False for i in drawn["evaluation"]) / 1500
    assert cal_failures == 50
    assert abs(ev_rate - drawn["evaluation_pool_failure_rate"]) < 0.03


def test_sampling_is_reproducible_from_the_seed() -> None:
    manifest = manifest_rows(n_instances=500, per_instance=2, failure_rate=0.8)
    a = swe.draw_samples(manifest, calibration_per_class=20, evaluation_size=50, seed=11)
    b = swe.draw_samples(manifest, calibration_per_class=20, evaluation_size=50, seed=11)
    assert a == b


# --- Leakage --------------------------------------------------------------------------------------


def test_judge_input_never_contains_label_or_verdict_fields() -> None:
    for target in (True, False):
        text = swe.judge_input(row(target=target))["text"]
        for value in SENTINELS.values():
            assert value not in text
        assert "True" not in text and "False" not in text


def test_judge_input_is_identical_whatever_the_label() -> None:
    assert swe.judge_input(row(target=True)) == swe.judge_input(row(target=False))


@pytest.mark.parametrize("marker", swe.LEAK_MARKERS)
def test_harness_output_inside_a_trajectory_excludes_the_row(marker: str) -> None:
    leaked = row()
    leaked["trajectory"][3]["text"] = f"output {marker} more"
    with pytest.raises(swe.LeakageError):
        swe.judge_input(leaked)


def test_truncation_keeps_issue_and_tail_and_says_what_was_omitted() -> None:
    long = row()
    long["trajectory"] = long["trajectory"][:2] + [
        {"role": "ai" if i % 2 else "user", "text": f"step {i} " + "x" * 2000} for i in range(40)
    ]
    prepared = swe.judge_input(long)
    assert prepared["truncated"] is True
    assert "Issue: x() crashes" in prepared["text"]
    assert "step 39" in prepared["text"] and "step 0 " not in prepared["text"]
    assert f"of {prepared['turns_total']} turns" in prepared["text"]
    assert len(prepared["text"]) < swe.ISSUE_CHARS + swe.TAIL_CHARS + swe.PATCH_CHARS + 1_000


def test_system_prompt_is_not_sent_as_trajectory_content() -> None:
    assert "SYSTEM" not in swe.judge_input(row())["text"].replace("## ", "")


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('{"verdict": "NOT_RESOLVED", "reason": "wrong file"}', True),
        ('```json\n{"verdict": "RESOLVED", "reason": "ok"}\n```', False),
        ('{"verdict": "MAYBE"}', None),
        ("I think it is resolved", None),
        ("", None),
        (None, None),
    ],
)
def test_invalid_judge_output_is_never_imputed(content: str | None, expected: bool | None) -> None:
    assert swe.parse_verdict(content) is expected


# --- Statistics -----------------------------------------------------------------------------------


def test_rogan_gladen_reference_value_and_explicit_statuses() -> None:
    status, value = swe.rogan_gladen(0.62, 0.8, 0.7, 0.1)
    assert status == "OK" and value == pytest.approx((0.62 + 0.7 - 1) / 0.5)
    assert swe.rogan_gladen(0.5, 0.55, 0.5, 0.1) == ("UNIDENTIFIABLE", None)
    assert swe.rogan_gladen(0.5, None, 0.9, 0.1) == ("UNDEFINED", None)
    status, value = swe.rogan_gladen(0.99, 0.8, 0.9, 0.1)  # (0.99+0.9-1)/0.7 = 1.27
    assert status == "OUT_OF_RANGE" and value == pytest.approx(0.89 / 0.7)  # not clamped


def records(n: int, failure_rate: float, sens: float, spec: float, seed: int, prefix: str):
    rng = random.Random(seed)
    out = []
    for i in range(n):
        truth = rng.random() < failure_rate
        judge = rng.random() < sens if truth else rng.random() >= spec
        out.append({"instance_id": f"{prefix}-{i}", "true_failure": truth, "judge_failure": judge})
    return out


def test_correction_recovers_prevalence_when_judge_error_transfers() -> None:
    cal = records(4000, 0.5, sens=0.85, spec=0.7, seed=1, prefix="c")
    ev = records(4000, 0.83, sens=0.85, spec=0.7, seed=2, prefix="e")
    result = swe.analyze(cal, ev, draws=300)
    e = result["evaluation"]
    assert result["status"] == "VALID"
    assert e["absolute_error_corrected"] < 0.03 < e["absolute_error_raw"]
    low, high = e["rogan_gladen_bootstrap95_unclamped"]
    assert low < e["hidden_label_failure_rate"] < high


def test_weak_judge_is_reported_not_corrected() -> None:
    cal = records(200, 0.5, sens=0.55, spec=0.5, seed=4, prefix="c")
    ev = records(200, 0.8, sens=0.55, spec=0.5, seed=5, prefix="e")
    result = swe.analyze(cal, ev, draws=300)
    assert result["status"] == "NOT_VALID"
    assert any(
        p.startswith(("POINT_ESTIMATE_UNIDENTIFIABLE", "UNSTABLE_BOOTSTRAP"))
        for p in result["problems"]
    )


def test_small_calibration_and_invalid_outputs_are_explicit() -> None:
    cal = records(12, 0.5, 0.9, 0.9, seed=6, prefix="c")
    cal[0]["judge_failure"] = None
    ev = records(50, 0.8, 0.9, 0.9, seed=7, prefix="e")
    result = swe.analyze(cal, ev, draws=300)
    assert result["invalid_judge_outputs"]["calibration"] == 1
    assert any(p.startswith("CALIBRATION_TOO_SMALL") for p in result["problems"])
    assert result["status"] == "NOT_VALID"


def test_bootstrap_resamples_whole_instances() -> None:
    groups = {"a": [(True, True)] * 5, "b": [(False, False)]}
    rng = random.Random(0)
    for _ in range(50):
        sample = swe._grouped_resample(groups, rng)
        assert len(sample) in {2, 6, 10}  # never splits instance "a"


def test_always_failure_baseline_cannot_be_corrected() -> None:
    ev = [{"instance_id": str(i), "true_failure": i % 5 != 0} for i in range(100)]
    base = swe.always_failure_baseline(ev)
    assert base["raw_failure_rate"] == 1.0
    assert base["absolute_error_raw"] == pytest.approx(0.2)
    assert base["rogan_gladen_status"] == "UNIDENTIFIABLE"


def test_youden_threshold_is_fit_on_calibration_values() -> None:
    values = [(10, False), (12, False), (30, True), (40, True), (11, True)]
    assert swe.youden_threshold(values) == 30


# --- Cost, budget and paid-call gates -------------------------------------------------------------


def test_cost_uses_pinned_prices() -> None:
    price = swe.PRICES_PER_MTOK["gpt-5.4-mini"]
    assert swe.cost_usd("gpt-5.4-mini", 1_000_000, 0) == pytest.approx(price["input"])
    assert swe.cost_usd("gpt-5.4-mini", 0, 1_000_000) == pytest.approx(price["output"])


def test_ledger_refuses_a_call_that_could_exceed_the_cap() -> None:
    ledger = swe.Ledger(hard_cap_usd=0.01, spent_usd=0.009)
    with pytest.raises(RuntimeError, match="HARD_CAP"):
        ledger.admit(0.002)


def test_paid_run_refuses_without_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "m.jsonl"
    manifest.write_text("")
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "rubric_sha256": hashlib.sha256(swe.RUBRIC.encode()).hexdigest(),
                "preprocess_version": swe.PREPROCESS_VERSION,
                "calibration": [],
                "evaluation": [],
            }
        )
    )
    argv = ["x", "--manifest", str(manifest), "--cache", str(tmp_path), "run", "--plan", str(plan)]
    argv += ["--which", "evaluation", "--hard-cap-usd", "1", "--out", str(tmp_path / "o.json")]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    with pytest.raises(SystemExit, match="approve-paid-api"):
        swe.main()


def test_frozen_rubric_cannot_change_after_planning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "m.jsonl"
    manifest.write_text("")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"rubric_sha256": "0" * 64, "preprocess_version": "x"}))
    argv = ["x", "--manifest", str(manifest), "--cache", str(tmp_path), "estimate"]
    argv += ["--plan", str(plan), "--which", "smoke", "--out", str(tmp_path / "o.json")]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit, match="rubric changed"):
        swe.main()


# --- Data access ----------------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code, self._body = status, body

    def json(self) -> dict[str, Any]:
        return self._body


def test_fetch_row_rejects_truncated_cells_and_caches(tmp_path: Path) -> None:
    truncated = {"rows": [{"row_idx": 5, "row": row(), "truncated_cells": ["trajectory"]}]}
    with pytest.raises(ValueError, match="truncated"):
        swe.fetch_row(5, tmp_path, get=lambda *a, **k: FakeResponse(200, truncated))
    full = {"rows": [{"row_idx": 6, "row": row(), "truncated_cells": []}]}
    calls = []

    def get(*a: Any, **k: Any) -> FakeResponse:
        calls.append(1)
        return FakeResponse(200, full)

    swe.fetch_row(6, tmp_path, get=get)
    swe.fetch_row(6, tmp_path, get=get)
    assert len(calls) == 1


def test_fetched_row_must_match_the_manifest() -> None:
    r = row()
    m = {
        "instance_id": r["instance_id"],
        "target": r["target"],
        "model_name": r["model_name"],
        "exit_status": r["exit_status"],
        "eval_logs_sha256": hashlib.sha256(r["eval_logs"].encode()).hexdigest(),
    }
    swe.verify_against_manifest(r, m)
    with pytest.raises(ValueError, match="target"):
        swe.verify_against_manifest({**r, "target": True}, m)
    with pytest.raises(ValueError, match="eval_logs"):
        swe.verify_against_manifest({**r, "eval_logs": "changed"}, m)


# --- Free audit, baselines and the shipped ARGUS estimator ----------------------------------


def audited_manifest(n: int = 3000) -> list[dict[str, Any]]:
    rng = random.Random(9)
    rows = []
    for i in range(n):
        failed = rng.random() < 0.83
        rows.append(
            {
                "row_idx": i,
                "instance_id": f"org__repo-{i // 2}",
                "model_name": "m",
                "target": not failed,
                "exit_status": "submitted",
                "ai_turns": rng.randint(30, 80) if failed else rng.randint(5, 45),
                "patch_present": True,
                "eval_logs_present": i % 10 != 0,
                "eval_verdict_line": "Some tests failed." if failed else "All tests passed.",
            }
        )
    return rows


def test_manifest_audit_counts_missing_evidence_and_balance() -> None:
    manifest = audited_manifest()
    audit = swe.manifest_audit(manifest)
    assert audit["rows"] == 3000
    assert audit["rows_without_eval_logs"] == 300
    assert audit["exclusions"] == {"NO_EVAL_LOGS": 300}
    assert audit["eligible_rows"] == 2700
    assert audit["instances"] == 1500
    assert 0.78 < audit["failure_rate_all_rows"] < 0.88


def test_free_baselines_run_the_full_pipeline_on_frozen_samples() -> None:
    manifest = audited_manifest()
    frozen = swe.draw_samples(manifest, calibration_per_class=60, evaluation_size=300, seed=5)
    result = swe.heuristic_baselines(manifest, frozen, draws=300, seed=0)
    assert result["always_predict_failure"]["rogan_gladen_status"] == "UNIDENTIFIABLE"
    turn = result["agent_turn_threshold"]
    assert turn["calibration"]["youden_j"] > 0.2
    shipped = turn["argus_measure_endpoint_equivalent"]
    assert shipped["calibration_source"].startswith(swe.PROVENANCE)
    assert shipped["status"] in {"available", "insufficient_calibration_data"}


# --- Stage selection, reuse, cap and crash safety (fake client; no network) ---------------


class FakeCompletions:
    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def create(self, **kwargs: Any) -> Any:
        self.calls += 1
        if self.fail:
            raise ConnectionError("network down")
        from types import SimpleNamespace as NS

        return NS(
            model="fake-model",
            usage=NS(
                prompt_tokens=1000,
                completion_tokens=50,
                prompt_tokens_details=NS(cached_tokens=0),
                completion_tokens_details=NS(reasoning_tokens=20),
            ),
            choices=[
                NS(
                    message=NS(content='{"verdict": "NOT_RESOLVED", "reason": "x"}'),
                    finish_reason="stop",
                )
            ],
        )


class FakeClient:
    def __init__(self, fail: bool = False) -> None:
        from types import SimpleNamespace as NS

        self.completions = FakeCompletions(fail)
        self.chat = NS(completions=self.completions)


def cached_rows(tmp_path: Path, ids: list[int]) -> dict[int, dict[str, Any]]:
    manifest = {}
    for i in ids:
        r = row(target=i % 2 == 0, row_idx=i, instance_id=f"org__repo-{i}")
        (tmp_path / f"row-{i}.json").write_text(json.dumps(r))
        manifest[i] = {
            "instance_id": r["instance_id"],
            "target": r["target"],
            "model_name": r["model_name"],
            "exit_status": r["exit_status"],
            "eval_logs_sha256": hashlib.sha256(r["eval_logs"].encode()).hexdigest(),
        }
    return manifest


def run_args(tmp_path: Path) -> Any:
    from types import SimpleNamespace as NS

    return NS(
        command="run",
        cache=tmp_path,
        model="gpt-5.4-mini",
        max_output_tokens=4000,
        reasoning_effort="low",
    )


def test_stage1_is_a_prefix_subset_of_the_frozen_plan() -> None:
    frozen = {"calibration": list(range(200)), "evaluation": list(range(1000, 1200))}
    rows = swe.stage_rows(frozen, 1)
    assert rows["calibration"] == list(range(50)) + list(range(100, 150))
    assert rows["evaluation"] == list(range(1000, 1100))
    stage2 = swe.stage_rows(frozen, 2)
    assert stage2["calibration"] == rows["calibration"]  # calibration stays fixed
    assert stage2["evaluation"] == list(range(1000, 1200))


def test_reused_judgments_are_not_called_again(tmp_path: Path) -> None:
    ids = [1, 2, 3]
    by_idx = cached_rows(tmp_path, ids)
    earlier = tmp_path / "smoke.json"
    earlier.write_text(
        json.dumps(
            {
                "summary": {"execution_status": "MEASURED_JUDGE_CALLS", "model": "gpt-5.4-mini"},
                "records": [{"row_idx": 1, "judge_failure": False, "cost_usd": 0.004}],
            }
        )
    )
    reuse = swe.reusable_judgments([earlier], "gpt-5.4-mini", "sha")
    client, ledger, records = FakeClient(), swe.Ledger(hard_cap_usd=1.0), []
    split = dict.fromkeys(ids, "calibration")
    swe._judge_rows(run_args(tmp_path), ids, by_idx, split, reuse, records, client, ledger)
    assert client.completions.calls == 2
    assert [r["row_idx"] for r in records] == ids
    assert records[0]["reused_from"].endswith("smoke.json")
    with pytest.raises(ValueError, match="model"):
        swe.reusable_judgments([earlier], "gpt-5.4", "sha")


def test_cap_stops_before_the_call_is_made(tmp_path: Path) -> None:
    ids = [1, 2]
    by_idx = cached_rows(tmp_path, ids)
    client, records = FakeClient(), []
    ledger = swe.Ledger(hard_cap_usd=0.015)  # one call's worst case (~0.019) does not fit
    split = dict.fromkeys(ids, "evaluation")
    swe._judge_rows(run_args(tmp_path), ids, by_idx, split, {}, records, client, ledger)
    assert client.completions.calls == 0
    assert records[0]["stopped"].startswith("HARD_CAP")
    assert ledger.spent_usd == 0


def test_api_errors_are_recorded_not_imputed_and_stop_after_three(tmp_path: Path) -> None:
    ids = [1, 2, 3, 4]
    by_idx = cached_rows(tmp_path, ids)
    client, records = FakeClient(fail=True), []
    split = dict.fromkeys(ids, "evaluation")
    ledger = swe.Ledger(hard_cap_usd=1.0)
    swe._judge_rows(run_args(tmp_path), ids, by_idx, split, {}, records, client, ledger)
    assert client.completions.calls == 3
    assert all(r["judge_failure"] is None and r["call_error"] == "ConnectionError" for r in records)
    assert records[-1]["stopped"] == "THREE_CONSECUTIVE_CALL_ERRORS"


def test_final_analysis_requires_every_stage_row(tmp_path: Path) -> None:
    manifest = audited_manifest()
    frozen = swe.draw_samples(manifest, calibration_per_class=100, evaluation_size=200, seed=5)
    rows = swe.stage_rows(frozen, 1)
    by_idx = {r["row_idx"]: r for r in manifest}
    judged = [
        {
            "row_idx": i,
            "judge_failure": by_idx[i]["target"] is False,
            "truncated": False,
            "cost_usd": 0.004,
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "latency_s": 1.0,
        }
        for i in rows["calibration"] + rows["evaluation"]
    ]
    path = tmp_path / "j.json"
    path.write_text(json.dumps({"records": judged[:-1]}))
    with pytest.raises(ValueError, match="no judgment"):
        swe.final_analysis(manifest, frozen, [path], 1, draws=300)
    path.write_text(json.dumps({"records": judged}))
    report = swe.final_analysis(manifest, frozen, [path], 1, draws=300)
    assert report["judge"]["calibration"]["youden_j"] == 1.0  # oracle judge
    assert report["expansion_criteria"]["all_passed"] is True
    assert report["usage"]["judgments"] == 200
