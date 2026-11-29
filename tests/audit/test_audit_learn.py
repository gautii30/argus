"""LEARN audit: adversarial attempts against the measured-evaluation and promotion gates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from argus_api import learn
from argus_api.models import Project, PromptPromotionEvent, PromptVersion
from argus_api.security import hash_api_key
from argus_api.seed import DEMO_PROJECT_ID
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from test_learn import BASELINE, REVIEWER_TOKEN, baseline_and_candidate, synthetic_run

from .conftest import Recorder


def measured_error(
    session_factory: sessionmaker[Session], candidate_id: str, b: Path, c: Path
) -> str:
    with session_factory() as session:
        try:
            learn.record_measured_from_runs(session, DEMO_PROJECT_ID, candidate_id, b, c)
            return "ACCEPTED"
        except learn.LearnError as exc:
            return exc.reason_code


def promote(
    client: TestClient, auth: dict[str, str], candidate_id: str, extra: dict[str, str]
) -> Any:
    return client.post(
        f"/prompt-versions/{candidate_id}/promote", headers={**auth, **extra}, json={}
    )


def state(session_factory: sessionmaker[Session], candidate_id: str) -> dict[str, Any]:
    with session_factory() as session:
        row = session.get(PromptVersion, candidate_id)
        events = session.scalar(select(func.count()).select_from(PromptPromotionEvent))
        return {"candidate_status": row.status if row else None, "promotion_events": events}


def with_reviewer(session_factory: sessionmaker[Session]) -> dict[str, str]:
    with session_factory() as session:
        learn.add_reviewer(session, DEMO_PROJECT_ID, "reviewer_alice", REVIEWER_TOKEN)
    return {"X-Argus-Reviewer-Token": REVIEWER_TOKEN}


def test_l01_benchmark_version_mismatch_is_not_comparable(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    recorder: Recorder,
) -> None:
    _, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[0, 1], task_ids=["16"])
    c = synthetic_run(tmp_path, "c", prompt=candidate["content"], rewards=[1, 1], task_ids=["16"])
    report = json.loads((c / "argus-comparison.json").read_text())
    report.update(tau2_version="2.1.0", tau2_commit="different-evaluator")
    (c / "argus-comparison.json").write_text(json.dumps(report))
    recorder.check(
        "L01",
        "Candidate measured on a different tau2 benchmark/evaluator version than the baseline",
        oracle="different evaluator => outcomes not comparable => refused",
        expected="RUNS_NOT_COMPARABLE",
        actual=measured_error(session_factory, candidate["id"], b, c),
    )


def test_l02_missing_candidate_outcome_is_refused(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    recorder: Recorder,
) -> None:
    _, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[1, 1], task_ids=["16"])
    c = synthetic_run(tmp_path, "c", prompt=candidate["content"], rewards=[1, 1], task_ids=["16"])
    results = c / "guard_on" / "task_16" / "official" / "results.json"
    data = json.loads(results.read_text())
    data["simulations"][1]["reward_info"] = None
    results.write_text(json.dumps(data))
    recorder.check(
        "L02",
        "One candidate trial has no official reward (scorer crash)",
        oracle="incomplete evidence must not be scored as a failure or a success => refused",
        expected="MISSING_OUTCOME",
        actual=measured_error(session_factory, candidate["id"], b, c),
    )


def test_l03_worse_candidate_cannot_be_promoted(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    recorder: Recorder,
) -> None:
    reviewer = with_reviewer(session_factory)
    _, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[1, 1, 1, 0], task_ids=["16", "17"])
    c = synthetic_run(
        tmp_path, "c", prompt=candidate["content"], rewards=[1, 0, 0, 0], task_ids=["16", "17"]
    )
    assert measured_error(session_factory, candidate["id"], b, c) == "ACCEPTED"
    r = promote(client, auth, candidate["id"], reviewer)
    recorder.check(
        "L03",
        "Deliberately worse candidate (1/4 vs 3/4) with a valid reviewer",
        oracle="success regression => refused, no state change",
        expected={
            "reason": "SUCCESS_REGRESSION",
            "candidate_status": "candidate",
            "promotion_events": 0,
        },
        actual={
            "reason": r.json()["detail"]["reason_code"],
            **state(session_factory, candidate["id"]),
        },
    )


def test_l04_equal_candidate_passes_non_regression_gate(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    recorder: Recorder,
) -> None:
    reviewer = with_reviewer(session_factory)
    _, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[1, 0], task_ids=["16"])
    c = synthetic_run(tmp_path, "c", prompt=candidate["content"], rewards=[1, 0], task_ids=["16"])
    assert measured_error(session_factory, candidate["id"], b, c) == "ACCEPTED"
    r = promote(client, auth, candidate["id"], reviewer)
    recorder.check(
        "L04",
        "Candidate exactly equal to baseline on 2 held-out trials",
        oracle="documented semantics: the gate is NON-REGRESSION, not proof of improvement",
        expected={"status": 200, "candidate_status": "released"},
        actual={
            "status": r.status_code,
            "candidate_status": state(session_factory, candidate["id"])["candidate_status"],
        },
    )


def test_l05_unauthenticated_forged_and_foreign_reviewers(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    recorder: Recorder,
) -> None:
    _, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[0, 1], task_ids=["16"])
    c = synthetic_run(tmp_path, "c", prompt=candidate["content"], rewards=[1, 1], task_ids=["16"])
    measured_error(session_factory, candidate["id"], b, c)
    with session_factory() as session:
        session.add(Project(id="p_foreign", name="F", api_key_hash=hash_api_key("foreign-key-123")))
        session.commit()
        learn.add_reviewer(
            session, "p_foreign", "foreign_reviewer", "foreign-reviewer-token-0123456789"
        )
    attempts = {
        "none": promote(client, auth, candidate["id"], {}),
        "forged": promote(client, auth, candidate["id"], {"X-Argus-Reviewer-Token": "f" * 32}),
        "foreign_project": promote(
            client,
            auth,
            candidate["id"],
            {"X-Argus-Reviewer-Token": "foreign-reviewer-token-0123456789"},
        ),
    }
    recorder.check(
        "L05",
        "Promotion with no reviewer, a forged token and another tenant's valid reviewer",
        oracle="reviewer credential must be valid for this project => 401, no state change",
        expected={
            "none": 401,
            "forged": 401,
            "foreign_project": 401,
            "candidate_status": "candidate",
        },
        actual={
            **{k: v.status_code for k, v in attempts.items()},
            "candidate_status": state(session_factory, candidate["id"])["candidate_status"],
        },
    )


def test_l06_same_run_as_baseline_and_candidate(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    recorder: Recorder,
) -> None:
    _, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[0, 1], task_ids=["16"])
    recorder.check(
        "L06",
        "The baseline run directory is submitted as the candidate's evidence too",
        oracle="evidence must be produced by the candidate prompt => refused",
        expected="PROMPT_MISMATCH",
        actual=measured_error(session_factory, candidate["id"], b, b),
    )


def test_l07_simulated_run_cannot_be_measured_evidence(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    recorder: Recorder,
) -> None:
    _, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[0, 1], task_ids=["16"])
    c = synthetic_run(
        tmp_path,
        "c",
        prompt=candidate["content"],
        rewards=[1, 1],
        task_ids=["16"],
        status="SIMULATED",
    )
    recorder.check(
        "L07",
        "A SIMULATED (mock LLM) run offered as candidate evidence",
        oracle="only MEASURED_OFFICIAL_RUN artifacts can support promotion",
        expected="NOT_MEASURED",
        actual=measured_error(session_factory, candidate["id"], b, c),
    )
