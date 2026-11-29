"""MEASURE audit: metric arithmetic, missing outcomes, duplicates and corrupted metadata."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from argus_api import learn
from argus_api.models import FailureFinding, LearnImport
from argus_api.seed import DEMO_PROJECT_ID
from argus_demo.evaluation_audit import audit_rows, audit_run, exact_mcnemar
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .conftest import Recorder

ROOT = Path(__file__).resolve().parents[2]
OCT28 = ROOT / "experiments" / "results" / "tau2-retail-final-20261028T184330Z"
PILOT = ROOT / "tests" / "fixtures" / "learn" / "tau2-retail-pilot-v2-20261029T055555Z"


def row(
    condition: str, task: str, trial: int, reward: float | None, seed: int = 1
) -> dict[str, Any]:
    return {
        "condition": condition,
        "task_id": task,
        "trial": trial,
        "seed": seed,
        "reward": reward,
        "db_match": None if reward is None else reward >= 1,
        "nl_assertions_met": True,
        "reward_basis": ["DB", "NL_ASSERTION"],
        "termination_reason": "user_stop",
        "error": None,
    }


def test_m01_zero_denominator(recorder: Recorder) -> None:
    result = audit_rows([])
    recorder.check(
        "M01",
        "No trials in either arm",
        oracle="no data => no rate and no interval (never 0%)",
        expected={"rate": None, "ci": None, "p": None},
        actual={
            "rate": result["arms"]["guard_on"]["success_rate"],
            "ci": result["arms"]["guard_on"]["wilson95"],
            "p": result["paired"]["exact_mcnemar_p"],
        },
    )


def test_m02_missing_outcome_is_excluded_and_reported(recorder: Recorder) -> None:
    rows = [
        row("guard_on", "1", 0, 1.0),
        row("guard_on", "1", 1, None),
        row("guard_on", "1", 2, 0.0),
    ]
    arm = audit_rows(rows)["arms"]["guard_on"]
    recorder.check(
        "M02",
        "One of three trials has no reward (crashed or unscored)",
        oracle="rate over scored trials, missing counted separately, worst-case sensitivity shown",
        expected={"rate": 0.5, "missing": 1, "worst_case": 1 / 3},
        actual={
            "rate": arm["success_rate"],
            "missing": arm["missing_outcome"],
            "worst_case": arm["success_rate_missing_as_failure"],
        },
    )


def test_m03_duplicates_unknown_conditions_and_seed_mismatch_flagged(recorder: Recorder) -> None:
    rows = [
        row("guard_on", "1", 0, 1.0),
        row("guard_on", "1", 0, 1.0),  # duplicate
        row("guard_off", "2", 0, 1.0, seed=1),
        row("guard_on", "2", 0, 0.0, seed=2),  # seed mismatch => not a valid pair
        row("guard_maybe", "3", 0, 1.0),  # corrupted condition label
    ]
    integrity = audit_rows(rows)["integrity"]
    recorder.check(
        "M03",
        "Corrupted run: duplicate trial, mismatched seeds, unknown condition",
        oracle="every defect is reported and the run is marked invalid",
        expected={"dup": 1, "seed": 1, "unknown": ["guard_maybe"], "valid": False},
        actual={
            "dup": len(integrity["duplicate_trials"]),
            "seed": len(integrity["seed_mismatch"]),
            "unknown": integrity["unknown_conditions"],
            "valid": integrity["valid"],
        },
    )


@pytest.mark.parametrize(
    ("b", "c", "p"), [(0, 5, 0.0625), (1, 2, 1.0), (0, 0, None), (0, 10, 0.001953125)]
)
def test_m04_exact_mcnemar_reference_values(
    recorder: Recorder, b: int, c: int, p: float | None
) -> None:
    recorder.check(
        f"M04[{b},{c}]",
        "Exact McNemar p-value against hand-computed binomial values",
        oracle="p = min(1, 2 * P[Bin(b+c, 0.5) <= min(b, c)])",
        expected=p,
        actual=exact_mcnemar(b, c),
    )


def test_m05_saved_oct28_result_reproduces_from_artifacts(recorder: Recorder) -> None:
    if not OCT28.exists():
        pytest.skip("saved run not present")
    result = audit_run(OCT28)
    recorder.check(
        "M05",
        "Recompute the published 11/15 vs 12/15 from raw tau2 artifacts",
        oracle="raw per-trial official rewards; pairs by (task, trial) with equal seeds",
        expected={
            "off": [11, 15],
            "on": [12, 15],
            "pairs": 15,
            "off_only": 1,
            "on_only": 2,
            "mcnemar_p": 1.0,
            "valid": True,
        },
        actual={
            "off": [
                result["arms"]["guard_off"]["successes"],
                result["arms"]["guard_off"]["with_outcome"],
            ],
            "on": [
                result["arms"]["guard_on"]["successes"],
                result["arms"]["guard_on"]["with_outcome"],
            ],
            "pairs": result["paired"]["pairs"],
            "off_only": result["paired"]["off_only"],
            "on_only": result["paired"]["on_only"],
            "mcnemar_p": result["paired"]["exact_mcnemar_p"],
            "valid": result["integrity"]["valid"],
        },
        evidence={
            "wilson_off": result["arms"]["guard_off"]["wilson95"],
            "wilson_on": result["arms"]["guard_on"]["wilson95"],
            "nl_judge_changed_outcome": result["arms"]["guard_on"]["reward_disagrees_with_db_check"]
            + result["arms"]["guard_off"]["reward_disagrees_with_db_check"],
        },
    )


def test_m06_repeated_import_is_idempotent(
    session_factory: sessionmaker[Session], recorder: Recorder
) -> None:
    with session_factory() as session:
        first = learn.import_run(session, DEMO_PROJECT_ID, PILOT)
        second = learn.import_run(session, DEMO_PROJECT_ID, PILOT)
        imports = session.scalar(select(func.count(LearnImport.id)))
        findings = session.scalar(select(func.count(FailureFinding.id)))
    recorder.check(
        "M06",
        "The same run directory imported twice",
        oracle="pinned by artifact SHA-256 => one import, findings not duplicated",
        expected={"same_id": True, "imports": 1, "findings": 7},
        actual={"same_id": first.id == second.id, "imports": imports, "findings": findings},
    )


def corrupted_copy(tmp_path: Path, mutate: Any) -> Path:
    target = tmp_path / PILOT.name
    shutil.copytree(PILOT, target)
    units = [json.loads(line) for line in (target / "units.jsonl").read_text().splitlines() if line]
    mutate(units, target)
    (target / "units.jsonl").write_text("".join(json.dumps(u) + "\n" for u in units))
    return target


def test_m07_import_counts_missing_reward_as_missing_not_failure(
    session_factory: sessionmaker[Session], recorder: Recorder, tmp_path: Path
) -> None:
    # Corrupt one guard_on trial: its official reward is absent (the scorer crashed).
    target = tmp_path / PILOT.name
    shutil.copytree(PILOT, target)
    official = target / "guard_on" / "task_8" / "official" / "results.json"
    data = json.loads(official.read_text())
    data["simulations"][0]["reward_info"] = None
    official.write_text(json.dumps(data))
    with session_factory() as session:
        record = learn.import_run(session, DEMO_PROJECT_ID, target)
        arm = record.summary["official_by_condition"]["guard_on"]
    recorder.check(
        "M07",
        "One guard_on trial has no reward in the official results (scorer crashed)",
        oracle="a missing outcome is not a failure: excluded from the denominator and reported",
        expected={"trials": 4, "scored": 3, "missing": 1},
        actual={
            "trials": arm["trials"],
            "scored": arm.get("scored", arm["trials"]),
            "missing": arm.get("missing", 0),
        },
        evidence=arm,
    )


def test_m08_import_rejects_duplicate_or_unknown_condition_units(
    session_factory: sessionmaker[Session], recorder: Recorder, tmp_path: Path
) -> None:
    def duplicate(units: list[dict[str, Any]], _: Path) -> None:
        units.append(dict(units[0]))

    target = corrupted_copy(tmp_path, duplicate)
    outcome = "imported"
    with session_factory() as session:
        try:
            learn.import_run(session, DEMO_PROJECT_ID, target)
        except learn.LearnError as exc:
            outcome = exc.reason_code
        imports = session.scalar(select(func.count(LearnImport.id)))
    recorder.check(
        "M08",
        "Run directory whose units list the same (condition, task) twice",
        oracle="a corrupted run is refused, not double-counted",
        expected={"outcome": "RUN_INTEGRITY", "imports": 0},
        actual={"outcome": outcome, "imports": imports},
    )


def test_m09_pattern_failure_count_excludes_missing_rewards(
    session_factory: sessionmaker[Session], recorder: Recorder, tmp_path: Path
) -> None:
    target = tmp_path / PILOT.name
    shutil.copytree(PILOT, target)
    for official in target.rglob("results.json"):
        data = json.loads(official.read_text())
        for sim in data["simulations"]:
            sim["reward_info"] = None
        official.write_text(json.dumps(data))
    with session_factory() as session:
        learn.import_run(session, DEMO_PROJECT_ID, target)
        summary = learn.pattern_summary(session, DEMO_PROJECT_ID)
    recorder.check(
        "M09",
        "Findings from a run whose official rewards are all missing",
        oracle="'failed officially' needs an official reward < 1; missing rewards are reported",
        expected={"failed_officially": 0, "without_reward": sum(p["findings"] for p in summary)},
        actual={
            "failed_officially": sum(p["conversations_failed_officially"] for p in summary),
            "without_reward": sum(p["conversations_without_official_reward"] for p in summary),
        },
    )


def test_m10_llm_judge_fields_are_parsed_strictly(recorder: Recorder) -> None:
    from argus_demo.evaluation_audit import trial_rows

    def unit(nl: list[dict[str, str]]) -> dict[str, object]:
        return {
            "condition": "guard_on",
            "task_id": "1",
            "simulations": [
                {"trial": 0, "seed": 1, "reward_info": {"reward": 1.0, "nl_assertions": nl}}
            ],
        }

    rows = {
        "empty": trial_rows([unit([])])[0],
        "string_false": trial_rows([unit([{"nl_assertion": "x", "met": "False"}])])[0],
        "string_true": trial_rows([unit([{"nl_assertion": "x", "met": "True"}])])[0],
    }
    recorder.check(
        "M10",
        "tau2 NL-assertion results: empty list, met='False', met='True'",
        oracle="empty => no judge ran (None); the string 'False' is not met",
        expected={"empty": (0, None), "string_false": (1, False), "string_true": (1, True)},
        actual={k: (r["nl_assertions_judged"], r["nl_assertions_met"]) for k, r in rows.items()},
    )
