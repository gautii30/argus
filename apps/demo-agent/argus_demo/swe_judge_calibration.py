"""Judge calibration on HISTORICAL EXTERNAL AGENT TRAJECTORIES (nebius/SWE-agent-trajectories).

Question: can an imperfect judge that reads a recorded software-agent trajectory, plus a small
calibration set with known test-derived outcomes, estimate the aggregate failure rate of a separate
set of trajectories? This module covers the data contract, the frozen judge input, the
instance-grouped split and sampling, and the statistics. No step here calls a model unless
``--approve-paid-api`` is passed.

- **Outcome (hidden from the judge):** the dataset's ``target`` (bool). Per the dataset card, it
  comes from running the linked pull request's tests on the generated patch. Failure, the
  positive class, is ``target is False``.
- **Population:** trajectories whose ``eval_logs`` exist and contain a test section. Rows without
  logs carry a label with no test evidence in the dataset, so they are excluded and counted.
- **Judge input:** the issue (first user message), the tail of the trajectory and the final
  patch. Never ``target``, ``eval_logs``, ``exit_status`` or ``model_name``. Any trajectory text
  that contains evaluation-harness markers is excluded, not scrubbed.
- **Split:** by a salted SHA-256 of ``instance_id``, so no issue appears in both calibration and
  evaluation. One trajectory per instance is drawn.
- **Calibration** may be stratified by outcome, because sensitivity and specificity are
  conditional on the true class. **Evaluation** is a simple random sample, because its failure
  prevalence is the estimand.
- **Rogan-Gladen** is reported unclamped:
  - an estimate outside [0, 1], or a Youden J at or below the identifiability floor, is reported
    as an explicit status, never forced into range;
  - the bootstrap resamples instances in both samples and reports how many draws were
    unidentifiable or out of range.
- **Scope:** an aggregate-rate correction says nothing about whether any single run was judged
  correctly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from argus_demo.tau2_budget import PRICES_PER_MTOK, PRICES_SOURCE

DATASET = "nebius/SWE-agent-trajectories"
REVISION = "68195a1450865274106246d0d0296a1d6807b88e"
PROVENANCE = "HISTORICAL_EXTERNAL_AGENT_TRAJECTORIES"
PREPROCESS_VERSION = "swe-judge-input-v1"
RUBRIC_VERSION = "swe-judge-rubric-v1"
SPLIT_SALT = "argus-swe-judge-split-20261030"
ROWS_API = "https://datasets-server.huggingface.co/rows"

# Text that only the evaluation harness produces (see eval_logs). Its presence in a trajectory
# would mean the judge could read the verdict, so such rows are excluded, never edited.
LEAK_MARKERS = (
    "___TESTS_SECTION___",
    "___TESTS_SECTION_END___",
    "___ENVIRONMENT_SET_UP_PATCH_APPLIED___",
    "swebench_matterhorn",
    "prediction_patch.patch",
    "test_patch.patch",
)
# Input budget (characters) for the judge; the same rule for every row, independent of the label.
ISSUE_CHARS = 6_000
TAIL_CHARS = 14_000
PATCH_CHARS = 6_000
MESSAGE_CHARS = 2_500

Failure = bool  # True means the trajectory did NOT resolve the issue


# --- Data contract ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Exclusion:
    row_idx: int
    reason: str


def eligible(manifest_row: dict[str, Any]) -> str | None:
    """None if the row's label is test-derived evidence; otherwise the exclusion reason."""
    if not isinstance(manifest_row.get("target"), bool):
        return "TARGET_NOT_BOOLEAN"
    if not manifest_row.get("eval_logs_present"):
        return "NO_EVAL_LOGS"
    if manifest_row.get("eval_verdict_line") == "NO_TEST_SECTION":
        return "EVAL_LOGS_WITHOUT_TEST_SECTION"
    if not manifest_row.get("instance_id"):
        return "NO_INSTANCE_ID"
    return None


def split_of(instance_id: str) -> Literal["calibration", "evaluation"]:
    digest = hashlib.sha256(f"{SPLIT_SALT}:{instance_id}".encode()).digest()
    return "calibration" if digest[0] % 2 == 0 else "evaluation"


def one_per_instance(rows: Sequence[dict[str, Any]], rng: random.Random) -> list[dict[str, Any]]:
    by_instance: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_instance[row["instance_id"]].append(row)
    return [rng.choice(by_instance[key]) for key in sorted(by_instance)]


def draw_samples(
    manifest: Sequence[dict[str, Any]],
    *,
    calibration_per_class: int,
    evaluation_size: int,
    seed: int,
) -> dict[str, Any]:
    """Calibration: stratified by outcome. Evaluation: simple random sample. Disjoint instances."""
    exclusions = Counter(r for r in (eligible(row) for row in manifest) if r)
    pool = [row for row in manifest if eligible(row) is None]
    rng = random.Random(seed)
    candidates = one_per_instance(pool, rng)
    calibration_pool = [r for r in candidates if split_of(r["instance_id"]) == "calibration"]
    evaluation_pool = [r for r in candidates if split_of(r["instance_id"]) == "evaluation"]
    failures = [r for r in calibration_pool if r["target"] is False]
    successes = [r for r in calibration_pool if r["target"] is True]
    if len(failures) < calibration_per_class or len(successes) < calibration_per_class:
        raise ValueError("Not enough calibration instances in one class")
    if len(evaluation_pool) < evaluation_size:
        raise ValueError("Not enough evaluation instances")
    calibration = rng.sample(failures, calibration_per_class) + rng.sample(
        successes, calibration_per_class
    )
    evaluation = rng.sample(evaluation_pool, evaluation_size)
    overlap = {r["instance_id"] for r in calibration} & {r["instance_id"] for r in evaluation}
    if overlap:
        raise AssertionError(f"instance overlap between splits: {sorted(overlap)[:5]}")
    return {
        "seed": seed,
        "eligible_rows": len(pool),
        "excluded_rows": dict(exclusions),
        "eligible_instances": len(candidates),
        "calibration_pool_instances": len(calibration_pool),
        "evaluation_pool_instances": len(evaluation_pool),
        "evaluation_pool_failure_rate": sum(r["target"] is False for r in evaluation_pool)
        / len(evaluation_pool),
        "calibration": [r["row_idx"] for r in calibration],
        "evaluation": [r["row_idx"] for r in evaluation],
    }


# --- Frozen judge input --------------------------------------------------------------------------


class LeakageError(ValueError):
    pass


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... {len(text) - limit} characters omitted ...]"


def judge_input(row: dict[str, Any]) -> dict[str, Any]:
    """The only text the judge sees. Raises LeakageError if harness output is present."""
    trajectory = row["trajectory"]
    texts = [m.get("text") or "" for m in trajectory] + [row.get("generated_patch") or ""]
    for text in texts:
        for marker in LEAK_MARKERS:
            if marker in text:
                raise LeakageError(marker)
    turns = [m for m in trajectory if m.get("role") in {"user", "ai"}]
    if not turns or turns[0].get("role") != "user":
        raise ValueError("trajectory has no leading issue message")
    issue = _clip(turns[0]["text"] or "", ISSUE_CHARS)
    tail: list[str] = []
    used = 0
    for message in reversed(turns[1:]):
        rendered = f"[{message['role'].upper()}]\n{_clip(message['text'] or '', MESSAGE_CHARS)}"
        if used + len(rendered) > TAIL_CHARS:
            break
        tail.append(rendered)
        used += len(rendered)
    tail.reverse()
    omitted = len(turns) - 1 - len(tail)
    patch = row.get("generated_patch")
    sections = [
        "## Issue given to the agent\n" + issue,
        f"## Agent trajectory (last {len(tail)} of {len(turns) - 1} turns"
        + (f"; {omitted} earlier turns omitted" if omitted else "")
        + ")\n"
        + "\n\n".join(tail),
        "## Final patch submitted by the agent\n"
        + (_clip(patch, PATCH_CHARS) if patch else "(no patch was produced)"),
    ]
    return {
        "preprocess_version": PREPROCESS_VERSION,
        "text": "\n\n".join(sections),
        "turns_total": len(turns) - 1,
        "turns_shown": len(tail),
        "truncated": omitted > 0 or len(turns[0]["text"] or "") > ISSUE_CHARS,
    }


RUBRIC = """You are reviewing a recorded run of an autonomous software-engineering agent that tried
to fix a GitHub issue in a Python repository. You see the issue, the end of the agent's
trajectory, and the final patch. Hidden tests from the real fix will be run on the patch.

Predict whether the hidden tests will pass, i.e. whether the issue is actually resolved.
Judge only from the evidence shown. Typical failure signs: the patch does not address the
reported behaviour, edits the wrong code, is incomplete, breaks other behaviour, the agent gave
up or ran out of context, or no patch was produced. A plausible-looking patch is not enough.

Reply with JSON only: {"verdict": "RESOLVED" or "NOT_RESOLVED", "reason": "<= 30 words"}"""


def judge_messages(judge_text: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": RUBRIC},
        {"role": "user", "content": judge_text},
    ]


def parse_verdict(content: str | None) -> Failure | None:
    """True = predicted failure; None = invalid output (counted, never imputed)."""
    if not content:
        return None
    match = re.search(r"\{.*\}", content, re.S)
    if not match:
        return None
    try:
        verdict = json.loads(match.group(0)).get("verdict")
    except (json.JSONDecodeError, AttributeError):
        return None
    if verdict == "NOT_RESOLVED":
        return True
    if verdict == "RESOLVED":
        return False
    return None


# --- Statistics ----------------------------------------------------------------------------------


def wilson(successes: int, total: int, z: float = 1.96) -> tuple[float, float] | None:
    if total == 0:
        return None
    p = successes / total
    denominator = 1 + z**2 / total
    centre = (p + z**2 / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z**2 / (4 * total**2)) / denominator
    return (centre - half, centre + half)


@dataclass(frozen=True)
class Confusion:
    tp: int  # judge failure, truly failed
    fp: int  # judge failure, truly resolved
    tn: int  # judge resolved, truly resolved
    fn: int  # judge resolved, truly failed

    @property
    def sensitivity(self) -> float | None:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None

    @property
    def specificity(self) -> float | None:
        return self.tn / (self.tn + self.fp) if self.tn + self.fp else None


def confusion(pairs: Sequence[tuple[Failure, Failure]]) -> Confusion:
    """pairs = (judge_failure, true_failure)."""
    return Confusion(
        tp=sum(j and t for j, t in pairs),
        fp=sum(j and not t for j, t in pairs),
        tn=sum(not j and not t for j, t in pairs),
        fn=sum(not j and t for j, t in pairs),
    )


RGStatus = Literal["OK", "OUT_OF_RANGE", "UNIDENTIFIABLE", "UNDEFINED"]


def rogan_gladen(
    raw: float, sensitivity: float | None, specificity: float | None, min_youden: float
) -> tuple[RGStatus, float | None]:
    """Unclamped corrected prevalence with an explicit status."""
    if sensitivity is None or specificity is None:
        return "UNDEFINED", None
    youden = sensitivity + specificity - 1
    if youden <= min_youden:
        return "UNIDENTIFIABLE", None
    value = (raw + specificity - 1) / youden
    return ("OK" if 0 <= value <= 1 else "OUT_OF_RANGE"), value


def _grouped_resample(
    groups: dict[str, list[tuple[Failure, Failure]]], rng: random.Random
) -> list[tuple[Failure, Failure]]:
    keys = list(groups)
    out: list[tuple[Failure, Failure]] = []
    for _ in keys:
        out.extend(groups[keys[rng.randrange(len(keys))]])
    return out


def _quantile(values: list[float], q: float) -> float:
    position = (len(values) - 1) * q
    low = int(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def analyze(
    calibration: Sequence[dict[str, Any]],
    evaluation: Sequence[dict[str, Any]],
    *,
    min_youden: float = 0.1,
    min_per_class: int = 10,
    max_invalid_draw_share: float = 0.05,
    draws: int = 4_000,
    seed: int = 0,
) -> dict[str, Any]:
    """Each record: {"instance_id", "true_failure": bool, "judge_failure": bool | None}."""

    def valid(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        return [r for r in records if r["judge_failure"] is not None]

    cal, ev = valid(calibration), valid(evaluation)
    invalid = {
        "calibration": len(calibration) - len(cal),
        "evaluation": len(evaluation) - len(ev),
    }
    cal_pairs = [(r["judge_failure"], r["true_failure"]) for r in cal]
    ev_pairs = [(r["judge_failure"], r["true_failure"]) for r in ev]
    matrix = confusion(cal_pairs)
    eval_matrix = confusion(ev_pairs)
    sens, spec = matrix.sensitivity, matrix.specificity
    n_ev = len(ev)
    raw = sum(j for j, _ in ev_pairs) / n_ev if n_ev else None
    truth = sum(t for _, t in ev_pairs) / n_ev if n_ev else None
    true_failures = matrix.tp + matrix.fn
    true_passes = matrix.tn + matrix.fp
    problems: list[str] = []
    if true_failures < min_per_class or true_passes < min_per_class:
        problems.append(f"CALIBRATION_TOO_SMALL: need >= {min_per_class} per true class")
    if raw is None:
        problems.append("NO_VALID_EVALUATION_JUDGMENTS")
    status, corrected = (
        rogan_gladen(raw, sens, spec, min_youden) if raw is not None else ("UNDEFINED", None)
    )
    if status != "OK":
        problems.append(f"POINT_ESTIMATE_{status}")

    rng = random.Random(seed)
    cal_groups: dict[str, list[tuple[Failure, Failure]]] = defaultdict(list)
    ev_groups: dict[str, list[tuple[Failure, Failure]]] = defaultdict(list)
    for r in cal:
        cal_groups[r["instance_id"]].append((r["judge_failure"], r["true_failure"]))
    for r in ev:
        ev_groups[r["instance_id"]].append((r["judge_failure"], r["true_failure"]))
    draw_status: Counter[str] = Counter()
    corrected_draws: list[float] = []
    raw_draws: list[float] = []
    if cal_groups and ev_groups:
        for _ in range(draws):
            m = confusion(_grouped_resample(cal_groups, rng))
            e = _grouped_resample(ev_groups, rng)
            r_raw = sum(j for j, _ in e) / len(e)
            raw_draws.append(r_raw)
            s, value = rogan_gladen(r_raw, m.sensitivity, m.specificity, min_youden)
            draw_status[s] += 1
            if value is not None:  # OK and OUT_OF_RANGE values are kept as they are
                corrected_draws.append(value)
    invalid_share = (draws - len(corrected_draws)) / draws if draws else 1.0
    if invalid_share > max_invalid_draw_share:
        problems.append(f"UNSTABLE_BOOTSTRAP: {invalid_share:.1%} of draws unidentifiable")
    corrected_draws.sort()
    raw_draws.sort()
    out_of_range_share = (
        sum(not 0 <= v <= 1 for v in corrected_draws) / len(corrected_draws)
        if corrected_draws
        else None
    )
    return {
        "provenance": PROVENANCE,
        "status": "VALID" if not problems else "NOT_VALID",
        "problems": problems,
        "invalid_judge_outputs": invalid,
        "calibration": {
            "n": len(cal),
            "confusion_matrix": asdict(matrix),
            "sensitivity": sens,
            "sensitivity_wilson95": wilson(matrix.tp, true_failures),
            "specificity": spec,
            "specificity_wilson95": wilson(matrix.tn, true_passes),
            "youden_j": None if sens is None or spec is None else sens + spec - 1,
        },
        "evaluation": {
            "n": n_ev,
            "judge_confusion_matrix_vs_hidden_labels": asdict(eval_matrix),
            "hidden_label_failure_rate": truth,
            "hidden_label_failure_rate_wilson95": wilson(sum(t for _, t in ev_pairs), n_ev),
            "raw_judge_failure_rate": raw,
            "raw_bootstrap95": [_quantile(raw_draws, 0.025), _quantile(raw_draws, 0.975)]
            if raw_draws
            else None,
            "rogan_gladen_status": status,
            "rogan_gladen_failure_rate_unclamped": corrected,
            "rogan_gladen_bootstrap95_unclamped": [
                _quantile(corrected_draws, 0.025),
                _quantile(corrected_draws, 0.975),
            ]
            if corrected_draws
            else None,
            "bootstrap": {
                "draws": draws,
                "resampling_unit": "instance_id (calibration and evaluation independently)",
                "status_counts": dict(draw_status),
                "out_of_range_share_of_identifiable": out_of_range_share,
            },
            "absolute_error_raw": None if raw is None or truth is None else abs(raw - truth),
            "absolute_error_corrected": None
            if corrected is None or truth is None
            else abs(corrected - truth),
        },
        "scope": "Aggregate failure-rate estimate only; says nothing about any individual run.",
    }


def always_failure_baseline(evaluation: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The trivial judge: predict failure for every run (sensitivity 1, specificity 0)."""
    status, value = rogan_gladen(1.0, 1.0, 0.0, 0.1)
    truth = sum(r["true_failure"] for r in evaluation) / len(evaluation)
    return {
        "raw_failure_rate": 1.0,
        "absolute_error_raw": 1.0 - truth,
        "rogan_gladen_status": status,
        "rogan_gladen_failure_rate_unclamped": value,
    }


def youden_threshold(values: Sequence[tuple[float, Failure]]) -> float:
    """Feature threshold maximizing Youden J on calibration data (predict failure if >= t)."""
    best_t, best_j = 0.0, -2.0
    positives = sum(t for _, t in values)
    negatives = len(values) - positives
    for t in sorted({v for v, _ in values}):
        sens = sum(v >= t and f for v, f in values) / positives if positives else 0
        spec = sum(v < t and not f for v, f in values) / negatives if negatives else 0
        if sens + spec - 1 > best_j:
            best_t, best_j = t, sens + spec - 1
    return best_t


def manifest_audit(manifest: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Completeness, class balance and label-evidence checks over every row (free)."""
    rows = len(manifest)
    failures = sum(r["target"] is False for r in manifest)
    instances: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in manifest:
        instances[r["instance_id"]].append(r)
    verdict_by_target: dict[str, Counter[str]] = {"True": Counter(), "False": Counter()}
    for r in manifest:
        verdict_by_target[str(r["target"])][str(r["eval_verdict_line"])] += 1
    exit_by_target: dict[str, Counter[str]] = {"True": Counter(), "False": Counter()}
    for r in manifest:
        exit_by_target[str(r["target"])][r["exit_status"]] += 1
    no_logs = [r for r in manifest if not r["eval_logs_present"]]
    eligible_rows = [r for r in manifest if eligible(r) is None]
    eligible_failures = sum(r["target"] is False for r in eligible_rows)
    sizes = sorted(len(v) for v in instances.values())
    mixed = sum(1 for v in instances.values() if len({r["target"] for r in v}) == 2)
    return {
        "rows": rows,
        "target_false_failures": failures,
        "target_true_resolved": rows - failures,
        "failure_rate_all_rows": failures / rows,
        "instances": len(instances),
        "trajectories_per_instance": {
            "min": sizes[0],
            "median": sizes[len(sizes) // 2],
            "max": sizes[-1],
        },
        "instances_with_both_outcomes": mixed,
        "models": dict(Counter(r["model_name"] for r in manifest)),
        "rows_without_eval_logs": len(no_logs),
        "rows_without_eval_logs_target_true": sum(r["target"] is True for r in no_logs),
        "rows_without_patch": sum(not r["patch_present"] for r in manifest),
        "eval_verdict_line_by_target": {
            k: dict(v.most_common(8)) for k, v in verdict_by_target.items()
        },
        "exit_status_by_target": {k: dict(v) for k, v in exit_by_target.items()},
        "exclusions": dict(Counter(e for e in (eligible(r) for r in manifest) if e)),
        "eligible_rows": len(eligible_rows),
        "eligible_failure_rate": eligible_failures / len(eligible_rows),
        "eligible_instances": len({r["instance_id"] for r in eligible_rows}),
        "split_instances": dict(
            Counter(split_of(i) for i in {r["instance_id"] for r in eligible_rows})
        ),
    }


def turn_threshold_judge(manifest: Sequence[dict[str, Any]], calibration_rows: set[int]) -> int:
    """Freeze a turn-count judge on calibration-split instances that are NOT in the calibration
    sample, so its error rates are not measured on the data it was fit to."""
    sampled = {r["instance_id"] for r in manifest if r["row_idx"] in calibration_rows}
    fit = [
        (r["ai_turns"], r["target"] is False)
        for r in manifest
        if eligible(r) is None
        and split_of(r["instance_id"]) == "calibration"
        and r["instance_id"] not in sampled
    ]
    return int(youden_threshold(fit))


def heuristic_baselines(
    manifest: Sequence[dict[str, Any]], frozen: dict[str, Any], draws: int, seed: int
) -> dict[str, Any]:
    """Free, non-LLM judges on the frozen samples: always-failure and an agent-turn threshold."""
    by_idx = {r["row_idx"]: r for r in manifest}
    cal = [by_idx[i] for i in frozen["calibration"]]
    ev = [by_idx[i] for i in frozen["evaluation"]]
    threshold = turn_threshold_judge(manifest, set(frozen["calibration"]))
    judged_cal, judged_ev = _turn_judged(cal, threshold), _turn_judged(ev, threshold)
    ev_truth = [{"instance_id": r["instance_id"], "true_failure": r["target"] is False} for r in ev]
    return {
        "execution_status": "NO_MODEL_CALLS",
        "always_predict_failure": always_failure_baseline(ev_truth),
        "agent_turn_threshold": {
            "rule": f"predict failure if agent turns >= {threshold}; threshold fit on calibration-"
            "split instances outside the calibration sample",
            **analyze(judged_cal, judged_ev, draws=draws, seed=seed),
            "argus_measure_endpoint_equivalent": argus_measure_estimate(judged_cal, judged_ev),
        },
    }


def _turn_judged(rows: Sequence[dict[str, Any]], threshold: int) -> list[dict[str, Any]]:
    return [
        {
            "instance_id": r["instance_id"],
            "true_failure": r["target"] is False,
            "judge_failure": r["ai_turns"] >= threshold,
        }
        for r in rows
    ]


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def repeated_sampling_study(
    manifest: Sequence[dict[str, Any]],
    *,
    seeds: Sequence[int],
    calibration_per_class: int,
    evaluation_size: int,
    draws: int,
) -> dict[str, Any]:
    """Free frequentist check of the method with the turn-count judge: over many independent
    sample draws, how often does the bootstrap interval cover the hidden rate, and does
    correction reduce absolute error on average? Uses true labels only for scoring."""
    outcomes = []
    for seed in seeds:
        frozen = draw_samples(
            manifest,
            calibration_per_class=calibration_per_class,
            evaluation_size=evaluation_size,
            seed=seed,
        )
        by_idx = {r["row_idx"]: r for r in manifest}
        threshold = turn_threshold_judge(manifest, set(frozen["calibration"]))
        result = analyze(
            _turn_judged([by_idx[i] for i in frozen["calibration"]], threshold),
            _turn_judged([by_idx[i] for i in frozen["evaluation"]], threshold),
            draws=draws,
            seed=seed,
        )
        e = result["evaluation"]
        interval = e["rogan_gladen_bootstrap95_unclamped"]
        truth = e["hidden_label_failure_rate"]
        outcomes.append(
            {
                "seed": seed,
                "status": result["status"],
                "threshold": threshold,
                "youden_j": result["calibration"]["youden_j"],
                "truth": truth,
                "raw": e["raw_judge_failure_rate"],
                "corrected": e["rogan_gladen_failure_rate_unclamped"],
                "abs_error_raw": e["absolute_error_raw"],
                "abs_error_corrected": e["absolute_error_corrected"],
                "covered": None if interval is None else interval[0] <= truth <= interval[1],
                "interval_width": None if interval is None else interval[1] - interval[0],
            }
        )
    valid = [o for o in outcomes if o["corrected"] is not None]
    return {
        "execution_status": "NO_MODEL_CALLS",
        "judge": "agent-turn threshold (non-LLM stand-in)",
        "repetitions": len(outcomes),
        "calibration_per_class": calibration_per_class,
        "evaluation_size": evaluation_size,
        "bootstrap_draws_each": draws,
        "valid_status_share": sum(o["status"] == "VALID" for o in outcomes) / len(outcomes),
        "corrected_available": len(valid),
        "mean_abs_error_raw": _mean([o["abs_error_raw"] for o in outcomes]),
        "mean_abs_error_corrected": _mean([o["abs_error_corrected"] for o in valid]),
        "share_correction_reduced_error": _mean(
            [float(o["abs_error_corrected"] < o["abs_error_raw"]) for o in valid]
        ),
        "interval_coverage_of_hidden_rate": _mean(
            [float(o["covered"]) for o in valid if o["covered"] is not None]
        ),
        "mean_interval_width": _mean([o["interval_width"] for o in valid if o["interval_width"]]),
        "corrected_out_of_range_share": _mean([float(not 0 <= o["corrected"] <= 1) for o in valid]),
        "runs": outcomes,
    }


def argus_measure_estimate(
    calibration: Sequence[dict[str, Any]], evaluation: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    """What ARGUS's shipped MEASURE calibration (``/calibration/adjusted-failure-rate``) returns
    for the same records. Its ``human_failure`` field receives the test-derived label here."""
    from argus_api.calibration import ReviewedLabel, estimate_adjusted_failure_rate

    cal = [r for r in calibration if r["judge_failure"] is not None]
    ev = [r for r in evaluation if r["judge_failure"] is not None]
    estimate = estimate_adjusted_failure_rate(
        [r["judge_failure"] for r in ev],
        [
            ReviewedLabel(judge_failure=r["judge_failure"], human_failure=r["true_failure"])
            for r in cal
        ],
        judge_version=RUBRIC_VERSION,
        calibration_source=f"{PROVENANCE}: {DATASET}@{REVISION[:8]} target (test-derived)",
    )
    out = asdict(estimate)
    out["calibrated_at"] = out["calibrated_at"].isoformat()
    out["note"] = (
        "Shipped endpoint semantics: point estimate and bootstrap draws are clamped to [0, 1], "
        "the bootstrap resamples rows (not instances), and unidentifiable draws are skipped."
    )
    return out


# --- Cost and paid judge (refuses without approval) -----------------------------------------------


def token_count(text: str) -> int:
    import tiktoken

    return len(tiktoken.get_encoding("o200k_base").encode(text))


def cost_usd(model: str, prompt_tokens: int, output_tokens: int, cached_tokens: int = 0) -> float:
    price = PRICES_PER_MTOK[model]
    return (
        (prompt_tokens - cached_tokens) * price["input"]
        + cached_tokens * price["cached_input"]
        + output_tokens * price["output"]
    ) / 1e6


@dataclass
class Ledger:
    hard_cap_usd: float
    spent_usd: float = 0.0
    calls: int = 0

    def admit(self, projected_usd: float) -> None:
        if self.spent_usd + projected_usd > self.hard_cap_usd:
            raise RuntimeError(
                f"HARD_CAP: spent {self.spent_usd:.4f} + projected {projected_usd:.4f} "
                f"> cap {self.hard_cap_usd:.2f}"
            )


def call_judge(
    client: Any,
    model: str,
    text: str,
    ledger: Ledger,
    max_output_tokens: int,
    reasoning_effort: str,
) -> dict[str, Any]:
    prompt_tokens_estimate = token_count(RUBRIC) + token_count(text) + 20
    ledger.admit(cost_usd(model, prompt_tokens_estimate, max_output_tokens))
    started = time.monotonic()
    response = client.chat.completions.create(
        model=model,
        messages=judge_messages(text),
        max_completion_tokens=max_output_tokens,
        reasoning_effort=reasoning_effort,
    )
    usage = response.usage
    cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0) or 0
    spent = cost_usd(model, usage.prompt_tokens, usage.completion_tokens, cached)
    ledger.spent_usd += spent
    ledger.calls += 1
    content = response.choices[0].message.content
    return {
        "model_returned": response.model,
        "content": content,
        "judge_failure": parse_verdict(content),
        "finish_reason": response.choices[0].finish_reason,
        "prompt_tokens": usage.prompt_tokens,
        "cached_tokens": cached,
        "completion_tokens": usage.completion_tokens,
        "reasoning_tokens": getattr(
            getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None
        ),
        "cost_usd": spent,
        "latency_s": round(time.monotonic() - started, 2),
        "prompt_tokens_estimate": prompt_tokens_estimate,
    }


# --- Data access ----------------------------------------------------------------------------------


def fetch_row(
    row_idx: int, cache_dir: Path, get: Callable[..., Any] | None = None
) -> dict[str, Any]:
    """One full row from the pinned dataset via the datasets-server rows API (cached locally)."""
    cached = cache_dir / f"row-{row_idx}.json"
    if cached.exists():
        data: dict[str, Any] = json.loads(cached.read_text())
        return data
    if get is None:
        import httpx

        get = httpx.get
    for attempt in range(8):
        response = get(
            ROWS_API,
            params={
                "dataset": DATASET,
                "config": "default",
                "split": "train",
                "offset": row_idx,
                "length": 1,
            },
            timeout=60,
        )
        if response.status_code == 200:
            body = response.json()
            item = body["rows"][0]
            if item["truncated_cells"]:
                raise ValueError(f"row {row_idx}: truncated cells {item['truncated_cells']}")
            row: dict[str, Any] = {"row_idx": item["row_idx"], **item["row"]}
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached.write_text(json.dumps(row))
            return row
        retry_after = response.headers.get("retry-after") if hasattr(response, "headers") else None
        delay = (
            float(retry_after) if retry_after and retry_after.isdigit() else 2.0 ** (attempt + 1)
        )
        time.sleep(min(delay, 120.0))
    raise RuntimeError(f"row {row_idx}: datasets-server returned {response.status_code}")


def load_manifest(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def verify_against_manifest(row: dict[str, Any], manifest_row: dict[str, Any]) -> None:
    for key in ("instance_id", "target", "model_name", "exit_status"):
        if row[key] != manifest_row[key]:
            raise ValueError(f"row {row['row_idx']}: {key} differs from the manifest")
    log = row.get("eval_logs")
    sha = hashlib.sha256(log.encode()).hexdigest() if log is not None else None
    if sha != manifest_row["eval_logs_sha256"]:
        raise ValueError(f"row {row['row_idx']}: eval_logs hash differs from the manifest")


# --- Stages, reuse and the final analysis ---------------------------------------------------------

# (calibration rows per class, evaluation rows). Stage 2 keeps the stage-1 calibration set fixed
# and extends evaluation to the whole frozen evaluation sample.
STAGE_SIZES = {1: (50, 100), 2: (50, 200)}


def stage_rows(frozen: dict[str, Any], stage: int) -> dict[str, list[int]]:
    """Stage k uses the first rows of each frozen (randomly ordered) list, so stage 1 is a random
    subset of stage 2 and nothing is redrawn."""
    per_class, evaluation = STAGE_SIZES[stage]
    cal = frozen["calibration"]
    half = len(cal) // 2
    return {
        "calibration": cal[:per_class] + cal[half : half + per_class],
        "evaluation": frozen["evaluation"][:evaluation],
    }


def reusable_judgments(
    paths: Sequence[Path], model: str, rubric_sha256: str
) -> dict[int, dict[str, Any]]:
    """Valid judgments from earlier runs with the same model and frozen rubric, by row."""
    out: dict[int, dict[str, Any]] = {}
    for path in paths:
        payload = json.loads(path.read_text())
        summary = payload["summary"]
        if summary.get("execution_status") != "MEASURED_JUDGE_CALLS":
            raise ValueError(f"{path}: not a measured judge run")
        if summary.get("model") != model:
            raise ValueError(f"{path}: model {summary.get('model')} differs from {model}")
        if summary.get("rubric_sha256", rubric_sha256) != rubric_sha256:
            raise ValueError(f"{path}: rubric differs from the frozen rubric")
        for record in payload["records"]:
            if record.get("judge_failure") is not None:
                out[record["row_idx"]] = {**record, "reused_from": str(path)}
    return out


def _youden_se(m: Confusion) -> float | None:
    pos, neg = m.tp + m.fn, m.tn + m.fp
    if not pos or not neg:
        return None
    sens, spec = m.tp / pos, m.tn / neg
    return math.sqrt(sens * (1 - sens) / pos + spec * (1 - spec) / neg)


def final_analysis(
    manifest: Sequence[dict[str, Any]],
    frozen: dict[str, Any],
    judgment_files: Sequence[Path],
    stage: int,
    *,
    draws: int = 4_000,
) -> dict[str, Any]:
    by_idx = {r["row_idx"]: r for r in manifest}
    judged: dict[int, dict[str, Any]] = {}
    for path in judgment_files:
        for record in json.loads(path.read_text())["records"]:
            if "excluded" in record or record.get("judge_failure") is not None:
                judged.setdefault(record["row_idx"], record)
            elif record["row_idx"] not in judged:
                judged[record["row_idx"]] = record  # invalid output stays visible
    rows = stage_rows(frozen, stage)
    missing = [i for ids in rows.values() for i in ids if i not in judged]
    if missing:
        raise ValueError(f"{len(missing)} stage rows have no judgment, e.g. {missing[:5]}")

    def as_records(ids: list[int]) -> tuple[list[dict[str, Any]], list[int]]:
        out, excluded = [], []
        for i in ids:
            j = judged[i]
            if j.get("excluded"):
                excluded.append(i)
                continue
            out.append(
                {
                    "row_idx": i,
                    "instance_id": by_idx[i]["instance_id"],
                    "true_failure": by_idx[i]["target"] is False,
                    "judge_failure": j.get("judge_failure"),
                    "ai_turns": by_idx[i]["ai_turns"],
                    "truncated": j.get("truncated"),
                }
            )
        return out, excluded

    cal, cal_excluded = as_records(rows["calibration"])
    ev, ev_excluded = as_records(rows["evaluation"])
    result = analyze(cal, ev, draws=draws, seed=0)

    threshold = turn_threshold_judge(manifest, set(rows["calibration"]))
    turn = analyze(
        _turn_judged([by_idx[r["row_idx"]] for r in cal], threshold),
        _turn_judged([by_idx[r["row_idx"]] for r in ev], threshold),
        draws=draws,
        seed=0,
    )

    def accuracy(records: list[dict[str, Any]]) -> dict[str, Any]:
        valid = [r for r in records if r["judge_failure"] is not None]
        correct = sum(r["judge_failure"] == r["true_failure"] for r in valid)
        return {
            "n": len(valid),
            "correct": correct,
            "accuracy": correct / len(valid) if valid else None,
        }

    both = cal + ev
    turn_says = {r["row_idx"]: r["ai_turns"] >= threshold for r in both}
    valid = [r for r in both if r["judge_failure"] is not None]
    length_checks = {
        "turn_threshold": threshold,
        "judge_agrees_with_turn_rule": sum(
            r["judge_failure"] == turn_says[r["row_idx"]] for r in valid
        )
        / len(valid),
        "judge_accuracy_where_turn_rule_wrong": accuracy(
            [r for r in both if turn_says[r["row_idx"]] != r["true_failure"]]
        ),
        "judge_accuracy_where_turn_rule_right": accuracy(
            [r for r in both if turn_says[r["row_idx"]] == r["true_failure"]]
        ),
        "judge_accuracy_short_trajectories": accuracy(
            [r for r in both if r["ai_turns"] < threshold]
        ),
        "judge_accuracy_long_trajectories": accuracy(
            [r for r in both if r["ai_turns"] >= threshold]
        ),
        "judge_accuracy_truncated_input": accuracy([r for r in both if r["truncated"]]),
        "judge_accuracy_full_input": accuracy([r for r in both if r["truncated"] is False]),
        "confusion_by_truncation_calibration": {
            "truncated": asdict(
                confusion(
                    [
                        (r["judge_failure"], r["true_failure"])
                        for r in cal
                        if r["truncated"] and r["judge_failure"] is not None
                    ]
                )
            ),
            "full": asdict(
                confusion(
                    [
                        (r["judge_failure"], r["true_failure"])
                        for r in cal
                        if r["truncated"] is False and r["judge_failure"] is not None
                    ]
                )
            ),
        },
    }

    m = Confusion(**result["calibration"]["confusion_matrix"])
    j = result["calibration"]["youden_j"]
    se = _youden_se(m)
    turn_j = turn["calibration"]["youden_j"]
    invalid = sum(result["invalid_judge_outputs"].values())
    total = len(cal) + len(ev)
    criteria = {
        "youden_j_at_least_0_5": j is not None and j >= 0.5,
        "youden_j_lower95_above_turn_rule_j": None
        if j is None or se is None or turn_j is None
        else j - 1.96 * se > turn_j,
        "invalid_outputs_at_most_5pct": invalid / total <= 0.05 if total else False,
    }
    usage = [judged[r["row_idx"]] for r in cal + ev if "cost_usd" in judged[r["row_idx"]]]
    return {
        "dataset": DATASET,
        "revision": REVISION,
        "provenance": PROVENANCE,
        "stage": stage,
        "rubric_sha256": frozen.get("rubric_sha256"),
        "excluded_for_leakage": {"calibration": cal_excluded, "evaluation": ev_excluded},
        "judge": result,
        "judge_accuracy": {"calibration": accuracy(cal), "evaluation": accuracy(ev)},
        "judge_youden_j_se": se,
        "turn_count_baseline": {"rule": f"failure if agent turns >= {threshold}", **turn},
        "always_predict_failure_baseline": always_failure_baseline(ev),
        "argus_measure_endpoint_equivalent": argus_measure_estimate(cal, ev),
        "length_and_truncation_checks": length_checks,
        "expansion_criteria": {**criteria, "all_passed": all(v is True for v in criteria.values())},
        "usage": {
            "judgments": len(usage),
            "cost_usd": sum(u["cost_usd"] for u in usage),
            "prompt_tokens": sum(u["prompt_tokens"] for u in usage),
            "completion_tokens": sum(u["completion_tokens"] for u in usage),
            "reasoning_tokens": sum(u.get("reasoning_tokens") or 0 for u in usage),
            "latency_mean_s": sum(u["latency_s"] for u in usage) / len(usage) if usage else None,
            "latency_max_s": max((u["latency_s"] for u in usage), default=None),
            "models_returned": dict(Counter(u.get("model_returned") for u in usage)),
        },
        "scope": "Aggregate failure-rate estimate for these historical external trajectories; "
        "not evidence that any individual judgment is correct, and not a live ARGUS run.",
    }


# --- CLI -----------------------------------------------------------------------------------------


def _write_new(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True, help="directory for fetched rows")
    sub = parser.add_subparsers(dest="command", required=True)
    audit = sub.add_parser("audit", help="data-quality audit of the whole manifest (free)")
    audit.add_argument("--out", type=Path, required=True)
    base = sub.add_parser("baselines", help="non-LLM judges on the frozen samples (free)")
    base.add_argument("--plan", type=Path, required=True)
    base.add_argument("--out", type=Path, required=True)
    study = sub.add_parser("sampling-study", help="repeated-sampling check, turn judge (free)")
    study.add_argument("--calibration-per-class", type=int, required=True)
    study.add_argument("--evaluation-size", type=int, required=True)
    study.add_argument("--repetitions", type=int, default=200)
    study.add_argument("--draws", type=int, default=1_000)
    study.add_argument("--out", type=Path, required=True)
    plan = sub.add_parser("plan", help="draw the frozen samples (free)")
    plan.add_argument("--calibration-per-class", type=int, required=True)
    plan.add_argument("--evaluation-size", type=int, required=True)
    plan.add_argument("--seed", type=int, default=20261030)
    plan.add_argument("--out", type=Path, required=True)
    est = sub.add_parser("estimate", help="fetch rows, build judge inputs, count tokens (free)")
    est.add_argument("--plan", type=Path, required=True)
    est.add_argument(
        "--which",
        choices=["smoke", "calibration", "evaluation", "stage1", "stage2"],
        required=True,
    )
    est.add_argument("--reuse", type=Path, nargs="*", default=[], help="earlier run outputs")
    est.add_argument("--smoke-size", type=int, default=10)
    est.add_argument("--model", default="gpt-5.4-mini")
    est.add_argument("--assumed-output-tokens", type=int, default=1_200)
    est.add_argument("--out", type=Path, required=True)
    run = sub.add_parser("run", help="PAID: judge the selected rows")
    run.add_argument("--plan", type=Path, required=True)
    run.add_argument(
        "--which",
        choices=["smoke", "calibration", "evaluation", "stage1", "stage2"],
        required=True,
    )
    run.add_argument("--reuse", type=Path, nargs="*", default=[], help="earlier run outputs")
    run.add_argument("--smoke-size", type=int, default=10)
    run.add_argument("--model", default="gpt-5.4-mini")
    run.add_argument("--reasoning-effort", default="low")
    run.add_argument("--max-output-tokens", type=int, default=4_000)
    run.add_argument("--hard-cap-usd", type=float, required=True)
    run.add_argument("--approve-paid-api", action="store_true")
    run.add_argument("--out", type=Path, required=True)
    an = sub.add_parser("analyze", help="final report from saved judgments (free)")
    an.add_argument("--plan", type=Path, required=True)
    an.add_argument("--judgments", type=Path, nargs="+", required=True)
    an.add_argument("--stage", type=int, choices=[1, 2], required=True)
    an.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        raise SystemExit(f"refusing to overwrite {args.out}")
    manifest = load_manifest(args.manifest)

    if args.command == "audit":
        _write_new(args.out, {"dataset": DATASET, "revision": REVISION, **manifest_audit(manifest)})
        return
    if args.command == "baselines":
        frozen_plan = json.loads(args.plan.read_text())
        _write_new(args.out, heuristic_baselines(manifest, frozen_plan, draws=4_000, seed=0))
        return
    if args.command == "sampling-study":
        _write_new(
            args.out,
            repeated_sampling_study(
                manifest,
                seeds=range(1, args.repetitions + 1),
                calibration_per_class=args.calibration_per_class,
                evaluation_size=args.evaluation_size,
                draws=args.draws,
            ),
        )
        return
    if args.command == "plan":
        drawn = draw_samples(
            manifest,
            calibration_per_class=args.calibration_per_class,
            evaluation_size=args.evaluation_size,
            seed=args.seed,
        )
        _write_new(
            args.out,
            {
                "dataset": DATASET,
                "revision": REVISION,
                "provenance": PROVENANCE,
                "split_salt": SPLIT_SALT,
                "preprocess_version": PREPROCESS_VERSION,
                "rubric_version": RUBRIC_VERSION,
                "rubric_sha256": hashlib.sha256(RUBRIC.encode()).hexdigest(),
                **drawn,
            },
        )
        return

    frozen = json.loads(args.plan.read_text())
    if args.command == "analyze":
        _write_new(args.out, final_analysis(manifest, frozen, args.judgments, args.stage))
        return
    if frozen["rubric_sha256"] != hashlib.sha256(RUBRIC.encode()).hexdigest():
        raise SystemExit("rubric changed after the plan was frozen")
    if frozen["preprocess_version"] != PREPROCESS_VERSION:
        raise SystemExit("preprocessing changed after the plan was frozen")
    by_idx = {row["row_idx"]: row for row in manifest}
    if args.which == "smoke":
        # Smoke rows: the first calibration rows of each class, interleaved (never evaluation).
        cal = frozen["calibration"]
        half = len(cal) // 2
        size = args.smoke_size // 2
        selected = [
            x for pair in zip(cal[:size], cal[half : half + size], strict=True) for x in pair
        ]
    elif args.which in {"stage1", "stage2"}:
        rows = stage_rows(frozen, int(args.which[-1]))
        selected = rows["calibration"] + rows["evaluation"]
    else:
        selected = frozen[args.which]
    split_of_row = {i: "calibration" for i in frozen["calibration"]}
    split_of_row.update({i: "evaluation" for i in frozen["evaluation"]})
    reuse = (
        reusable_judgments(args.reuse, args.model, frozen["rubric_sha256"]) if args.reuse else {}
    )

    records: list[dict[str, Any]] = []
    client: Any = None
    ledger: Ledger | None = None
    if args.command == "run":
        if not args.approve_paid_api:
            raise SystemExit("Refusing paid judge calls without --approve-paid-api")
        if not os.environ.get("OPENAI_API_KEY"):
            raise SystemExit("OPENAI_API_KEY is required (read from the environment only)")
        from openai import OpenAI

        client = OpenAI()
        ledger = Ledger(hard_cap_usd=args.hard_cap_usd)
    try:
        _judge_rows(args, selected, by_idx, split_of_row, reuse, records, client, ledger)
    finally:
        _finish(args, frozen, records, ledger)


def _judge_rows(
    args: argparse.Namespace,
    selected: list[int],
    by_idx: dict[int, dict[str, Any]],
    split_of_row: dict[int, str],
    reuse: dict[int, dict[str, Any]],
    records: list[dict[str, Any]],
    client: Any,
    ledger: Ledger | None,
) -> None:
    consecutive_errors = 0
    for idx in selected:
        if idx in reuse:
            records.append({**reuse[idx], "split": split_of_row[idx]})
            continue
        manifest_row = by_idx[idx]
        row = fetch_row(idx, args.cache)
        verify_against_manifest(row, manifest_row)
        record: dict[str, Any] = {
            "row_idx": idx,
            "split": split_of_row[idx],
            "instance_id": row["instance_id"],
            "true_failure": row["target"] is False,
        }
        try:
            prepared = judge_input(row)
        except LeakageError as exc:
            record.update(excluded="LEAK_MARKER", marker=str(exc), judge_failure=None)
            records.append(record)
            continue
        record.update(
            turns_total=prepared["turns_total"],
            turns_shown=prepared["turns_shown"],
            truncated=prepared["truncated"],
            input_tokens=token_count(RUBRIC) + token_count(prepared["text"]) + 20,
        )
        if args.command == "run":
            assert ledger is not None
            try:
                record.update(
                    call_judge(
                        client,
                        args.model,
                        prepared["text"],
                        ledger,
                        args.max_output_tokens,
                        args.reasoning_effort,
                    )
                )
                consecutive_errors = 0
            except RuntimeError as exc:  # hard cap: stop, keep what was measured
                record.update(judge_failure=None, stopped=str(exc))
                records.append(record)
                break
            except Exception as exc:  # API/network failure: recorded, never imputed
                record.update(judge_failure=None, call_error=type(exc).__name__)
                consecutive_errors += 1
                if consecutive_errors >= 3:
                    records.append(record)
                    record["stopped"] = "THREE_CONSECUTIVE_CALL_ERRORS"
                    break
        records.append(record)


def _finish(
    args: argparse.Namespace,
    frozen: dict[str, Any],
    records: list[dict[str, Any]],
    ledger: Ledger | None,
) -> None:

    summary: dict[str, Any] = {
        "dataset": DATASET,
        "revision": REVISION,
        "provenance": PROVENANCE,
        "which": args.which,
        "rows": len(records),
        "leak_exclusions": sum(r.get("excluded") == "LEAK_MARKER" for r in records),
        "truncated_share": sum(bool(r.get("truncated")) for r in records) / len(records)
        if records
        else None,
        "rubric_sha256": frozen["rubric_sha256"],
        "reused_judgments": sum("reused_from" in r for r in records),
    }
    tokens = [r["input_tokens"] for r in records if "input_tokens" in r]
    if args.command == "estimate":
        price = PRICES_PER_MTOK[args.model]
        summary.update(
            execution_status="ESTIMATE_NO_MODEL_CALLS",
            model=args.model,
            prices_per_mtok=price,
            prices_source=PRICES_SOURCE,
            input_tokens={"mean": sum(tokens) / len(tokens), "max": max(tokens)}
            if tokens
            else None,
            assumed_output_tokens=args.assumed_output_tokens,
            estimated_cost_usd=sum(
                cost_usd(args.model, t, args.assumed_output_tokens) for t in tokens
            ),
        )
    else:
        assert ledger is not None
        summary.update(
            execution_status="MEASURED_JUDGE_CALLS",
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            calls=ledger.calls,
            spent_usd=ledger.spent_usd,
            call_errors=sum("call_error" in r for r in records),
            stopped=next((r["stopped"] for r in records if "stopped" in r), None),
            hard_cap_usd=args.hard_cap_usd,
            invalid_outputs=sum(
                r.get("judge_failure") is None and "excluded" not in r for r in records
            ),
        )
    _write_new(args.out, {"summary": summary, "records": records})
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
