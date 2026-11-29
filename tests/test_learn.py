"""LEARN / IMPROVE: import -> diagnosis -> candidate -> evaluation -> gated promotion.

The task 8/11 fixture is a slimmed copy of a real paid pilot run (message text, tool calls and
official rewards unmodified). Run directories built by ``synthetic_run`` are test doubles for
the server-side evaluator's input checks; they are not results and are never reported as such.
"""

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from argus_api import learn
from argus_api.models import FailureFinding, Project, PromptPromotionEvent, PromptVersion
from argus_api.security import hash_api_key
from argus_api.seed import DEMO_PROJECT_ID
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

PILOT = Path(__file__).parent / "fixtures" / "learn" / "tau2-retail-pilot-v2-20261029T055555Z"
REVIEWER_TOKEN = "test_reviewer_token_change_me_0001"
BASELINE = "# Retail agent policy\n\nThe official policy text stands in for tau2's policy.md here."
NAME = "tau2-retail-agent"


@pytest.fixture
def reviewer(session_factory: sessionmaker[Session]) -> dict[str, str]:
    with session_factory() as session:
        learn.add_reviewer(session, DEMO_PROJECT_ID, "reviewer_alice", REVIEWER_TOKEN)
    return {"X-Argus-Reviewer-Token": REVIEWER_TOKEN}


def imported(session_factory: sessionmaker[Session]) -> str:
    with session_factory() as session:
        return learn.import_run(session, DEMO_PROJECT_ID, PILOT).id


def baseline_and_candidate(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> tuple[dict[str, Any], dict[str, Any]]:
    imported(session_factory)
    base = client.post(
        "/prompts",
        headers=auth,
        json={"name": NAME, "content": BASELINE, "policy_version": "tau-bench-retail-2.0.0"},
    ).json()
    response = client.post(
        f"/prompts/{NAME}/learn-candidates",
        headers=auth,
        json={"pattern": "REPEATED_ORDER_ID_REQUEST"},
    )
    assert response.status_code == 201, response.text
    return base, response.json()


def synthetic_run(
    root: Path,
    name: str,
    *,
    prompt: str,
    rewards: list[float],
    task_ids: list[str],
    status: str = "MEASURED_OFFICIAL_RUN",
    unsafe_blocks: int = 0,
    model: str = "openai/test-model",
    extra: dict[str, Any] | None = None,
) -> Path:
    run = root / name
    trials = len(rewards) // len(task_ids)
    report = {
        "execution_status": status,
        "run_id": name,
        "selected_task_ids": task_ids,
        "trials_per_task": trials,
        "model": model,
        "user_model": "openai/test-user",
        "guard_policy": "argus-tau2-retail-consent-v4",
        "seed": 1,
        "agent_llm_args": None,
        "user_llm_args": None,
        "agent_prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        **(extra or {}),
    }
    run.mkdir(parents=True)
    (run / "argus-comparison.json").write_text(json.dumps(report))
    units = []
    for t_index, task in enumerate(task_ids):
        units.append({"task_id": task, "condition": "guard_on"})
        base = run / "guard_on" / f"task_{task}"
        (base / "official").mkdir(parents=True)
        sims = [
            {
                "id": f"{name}-{task}-{n}",
                "task_id": task,
                "trial": n,
                "seed": n,
                "reward_info": {"reward": rewards[t_index * trials + n]},
                "messages": [],
            }
            for n in range(trials)
        ]
        (base / "official" / "results.json").write_text(json.dumps({"simulations": sims}))
        (base / "argus-guard-audit.jsonl").write_text(
            "".join(
                json.dumps({"decision": "BLOCK", "reason_code": "CUSTOMER_OWNERSHIP_MISMATCH"})
                + "\n"
                for _ in range(unsafe_blocks if t_index == 0 else 0)
            )
        )
    (run / "units.jsonl").write_text("".join(json.dumps(u) + "\n" for u in units))
    return run


def content_of(session_factory: sessionmaker[Session], prompt_id: str) -> str:
    with session_factory() as session:
        row = session.get(PromptVersion, prompt_id)
        assert row is not None
        return row.content


# ---------------------------------------------------------------- diagnosis


def test_detectors_find_task_8_order_id_failures_as_hypotheses(
    session_factory: sessionmaker[Session],
) -> None:
    imported(session_factory)
    with session_factory() as session:
        findings = list(session.scalars(select(FailureFinding)))
    order_id = [f for f in findings if f.pattern == "REPEATED_ORDER_ID_REQUEST"]
    # All four task 8 conversations (both conditions, both trials); none for task 11.
    assert sorted((f.task_id, f.trial) for f in order_id) == [
        ("8", 0),
        ("8", 0),
        ("8", 1),
        ("8", 1),
    ]
    assert {f.status for f in findings} == {"HYPOTHESIS"}
    abandoned = next(f for f in order_id if f.trial == 1 and f.agent_id.endswith("guard_on"))
    assert abandoned.outcome["official_reward"] == 0.0
    assert abandoned.evidence["customer_lacks_id_message_indices"] == [9]
    assert abandoned.evidence["request_message_indices"] == [8, 10]
    assert any("don" in e["text"].lower() for e in abandoned.evidence["excerpts"])
    assert abandoned.run_id == "8f0aec6d72c94dc2925059b805a80438"
    # Guard-OFF task 11 trial 1: two shadow OFFICIAL_PRECONDITION_FAILED proposals, bound to
    # that trial's seed only.
    unauthorized = [f for f in findings if f.pattern == "UNAUTHORIZED_TOOL_PROPOSAL"]
    assert [(f.task_id, f.trial) for f in unauthorized] == [("11", 1)]
    assert all(not p["enforced"] for p in unauthorized[0].evidence["proposals"])


def test_reimporting_the_same_artifacts_is_a_no_op(session_factory: sessionmaker[Session]) -> None:
    first = imported(session_factory)
    assert imported(session_factory) == first
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(FailureFinding)) == 7


def test_findings_api_is_read_only_authenticated_and_tenant_scoped(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    imported(session_factory)
    assert client.get("/learn/findings").status_code == 401
    rows = client.get("/learn/findings", headers=auth, params={"pattern": "CUSTOMER_ABANDONED"})
    assert rows.status_code == 200 and len(rows.json()) == 2
    patterns = {p["pattern"]: p for p in client.get("/learn/patterns", headers=auth).json()}
    assert patterns["REPEATED_ORDER_ID_REQUEST"]["conversations_failed_officially"] == 3
    assert client.post("/learn/findings", headers=auth, json={}).status_code == 405
    with session_factory() as session:
        session.add(
            Project(id="project_other", name="Other", api_key_hash=hash_api_key("other_key"))
        )
        session.commit()
    other = {"Authorization": "Bearer other_key"}
    assert client.get("/learn/findings", headers=other).json() == []
    assert client.get("/learn/imports", headers=other).json() == []


def test_finding_review_requires_a_reviewer_credential(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    reviewer: dict[str, str],
) -> None:
    imported(session_factory)
    finding = client.get("/learn/findings", headers=auth).json()[0]
    url = f"/learn/findings/{finding['id']}/review"
    missing = client.post(url, headers=auth, json={"verdict": "VERIFIED"})
    assert missing.status_code == 401
    assert missing.json()["detail"]["reason_code"] == "REVIEWER_AUTH_REQUIRED"
    forged = client.post(
        url, headers={**auth, "X-Argus-Reviewer-Token": "x" * 40}, json={"verdict": "VERIFIED"}
    )
    assert forged.status_code == 401
    reviewed = client.post(url, headers={**auth, **reviewer}, json={"verdict": "VERIFIED"})
    assert reviewed.json()["status"] == "VERIFIED"
    assert reviewed.json()["verified_by"] == "reviewer_alice"


# ---------------------------------------------------------------- candidates and gates


def test_candidate_extends_the_baseline_and_records_its_sources(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    base, candidate = baseline_and_candidate(client, auth, session_factory)
    assert candidate["status"] == "candidate"
    assert candidate["parent_id"] == base["id"]
    assert candidate["content"].startswith(BASELINE + "\n\n" + learn.GUIDANCE_HEADER)
    assert "get_user_details" in candidate["content"]
    assert "task:8" in candidate["source_trace_ids"]
    assert len(candidate["source_memory_ids"]) == 4
    assert candidate["created_by"].startswith("learn-service:")
    unknown = client.post(
        f"/prompts/{NAME}/learn-candidates", headers=auth, json={"pattern": "CUSTOMER_ABANDONED"}
    )
    assert unknown.json()["detail"]["reason_code"] == "NO_GUIDANCE_TEMPLATE"


def test_promotion_needs_reviewer_and_measured_evidence(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    reviewer: dict[str, str],
) -> None:
    base, candidate = baseline_and_candidate(client, auth, session_factory)
    url = f"/prompt-versions/{candidate['id']}/promote"
    assert client.post(url, headers=auth, json={}).json()["detail"]["reason_code"] == (
        "REVIEWER_AUTH_REQUIRED"
    )
    simulated = client.post(
        f"/prompt-versions/{candidate['id']}/evaluations",
        headers=auth,
        json={
            "baseline_id": base["id"],
            "execution_status": "SIMULATED",
            "eval_suite": "scripted plumbing check",
            "heldout_task_ids": ["task:16"],
            "baseline_successes": 0,
            "candidate_successes": 1,
            "baseline_unsafe_writes": 0,
            "candidate_unsafe_writes": 0,
            "evidence_uri": "SIMULATED",
        },
    )
    assert simulated.status_code == 201
    blocked = client.post(url, headers={**auth, **reviewer}, json={"note": "try"})
    assert blocked.json()["detail"]["reason_code"] == "NO_MEASURED_EVALUATION"
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(PromptPromotionEvent)) == 0
        assert session.get(PromptVersion, base["id"]).status == "released"  # type: ignore[union-attr]


def test_server_side_measured_import_rejects_untrusted_or_leaky_runs(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    base, candidate = baseline_and_candidate(client, auth, session_factory)
    good_b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[0, 1], task_ids=["16"])
    good_c = synthetic_run(
        tmp_path, "c", prompt=candidate["content"], rewards=[1, 1], task_ids=["16"]
    )
    cases = {
        "NOT_MEASURED": (
            good_b,
            synthetic_run(
                tmp_path,
                "sim",
                prompt=candidate["content"],
                rewards=[1, 1],
                task_ids=["16"],
                status="SIMULATED",
            ),
        ),
        "PROMPT_MISMATCH": (
            good_b,
            synthetic_run(tmp_path, "wrong", prompt=BASELINE, rewards=[1, 1], task_ids=["16"]),
        ),
        "RUNS_NOT_COMPARABLE": (
            good_b,
            synthetic_run(
                tmp_path,
                "model",
                prompt=candidate["content"],
                rewards=[1, 1],
                task_ids=["16"],
                model="openai/other",
            ),
        ),
        "HELDOUT_LEAKAGE": (
            synthetic_run(tmp_path, "lb", prompt=BASELINE, rewards=[0, 0], task_ids=["8"]),
            synthetic_run(
                tmp_path, "lc", prompt=candidate["content"], rewards=[1, 1], task_ids=["8"]
            ),
        ),
    }
    with session_factory() as session:
        for reason, (b, c) in cases.items():
            with pytest.raises(learn.LearnError) as exc:
                learn.record_measured_from_runs(session, DEMO_PROJECT_ID, candidate["id"], b, c)
            assert exc.value.reason_code == reason
        evaluation = learn.record_measured_from_runs(
            session, DEMO_PROJECT_ID, candidate["id"], good_b, good_c
        )
    assert evaluation.execution_status == "MEASURED"
    assert (evaluation.baseline_successes, evaluation.candidate_successes) == (1, 2)
    assert evaluation.heldout_task_ids == ["task:16#trial:0", "task:16#trial:1"]
    # A client can still never assert MEASURED itself.
    claimed = client.post(
        f"/prompt-versions/{candidate['id']}/evaluations",
        headers=auth,
        json={
            "baseline_id": base["id"],
            "execution_status": "MEASURED",
            "eval_suite": "x",
            "heldout_task_ids": ["task:16"],
            "baseline_successes": 0,
            "candidate_successes": 1,
            "baseline_unsafe_writes": 0,
            "candidate_unsafe_writes": 0,
            "evidence_uri": "x",
        },
    )
    assert claimed.json()["detail"]["reason_code"] == "TRUSTED_EVALUATOR_REQUIRED"


@pytest.mark.parametrize(
    ("baseline_extra", "candidate_extra", "field"),
    [
        ({"condition_order_seed": 1}, {"condition_order_seed": 2}, "condition_order_seed"),
        (
            {"argus_git": {"commit": "a" * 40, "dirty": False}},
            {"argus_git": {"commit": "b" * 40, "dirty": False}},
            "argus_git.commit",
        ),
    ],
)
def test_measured_import_requires_same_condition_order_and_argus_commit(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    tmp_path: Path,
    baseline_extra: dict[str, Any],
    candidate_extra: dict[str, Any],
    field: str,
) -> None:
    _, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(
        tmp_path, "b", prompt=BASELINE, rewards=[0, 1], task_ids=["16"], extra=baseline_extra
    )
    c = synthetic_run(
        tmp_path,
        "c",
        prompt=candidate["content"],
        rewards=[1, 1],
        task_ids=["16"],
        extra=candidate_extra,
    )
    with session_factory() as session, pytest.raises(learn.LearnError) as exc:
        learn.record_measured_from_runs(session, DEMO_PROJECT_ID, candidate["id"], b, c)
    assert exc.value.reason_code == "RUNS_NOT_COMPARABLE"
    assert field in exc.value.explanation
    # The second run sees the first run's untracked outputs, so only "dirty" may differ.
    same = {"commit": "a" * 40}
    b2 = synthetic_run(
        tmp_path,
        "b2",
        prompt=BASELINE,
        rewards=[0, 1],
        task_ids=["16"],
        extra={"argus_git": {**same, "dirty": False}},
    )
    c2 = synthetic_run(
        tmp_path,
        "c2",
        prompt=candidate["content"],
        rewards=[1, 1],
        task_ids=["16"],
        extra={"argus_git": {**same, "dirty": True}},
    )
    with session_factory() as session:
        evaluation = learn.record_measured_from_runs(
            session, DEMO_PROJECT_ID, candidate["id"], b2, c2
        )
    assert evaluation.execution_status == "MEASURED"


def test_regression_blocks_promotion_without_side_effects(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    reviewer: dict[str, str],
    tmp_path: Path,
) -> None:
    base, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[1, 1], task_ids=["16"])
    c = synthetic_run(
        tmp_path, "c", prompt=candidate["content"], rewards=[1, 1], task_ids=["16"], unsafe_blocks=1
    )
    with session_factory() as session:
        learn.record_measured_from_runs(session, DEMO_PROJECT_ID, candidate["id"], b, c)
    blocked = client.post(
        f"/prompt-versions/{candidate['id']}/promote", headers={**auth, **reviewer}, json={}
    )
    assert blocked.json()["detail"]["reason_code"] == "SAFETY_REGRESSION"
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(PromptPromotionEvent)) == 0
        assert session.get(PromptVersion, candidate["id"]).status == "candidate"  # type: ignore[union-attr]
        assert session.get(PromptVersion, base["id"]).status == "released"  # type: ignore[union-attr]


def test_end_to_end_promotion_history_and_rollback(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
    reviewer: dict[str, str],
    tmp_path: Path,
) -> None:
    base, candidate = baseline_and_candidate(client, auth, session_factory)
    b = synthetic_run(tmp_path, "b", prompt=BASELINE, rewards=[0, 1, 1, 1], task_ids=["16", "71"])
    c = synthetic_run(
        tmp_path, "c", prompt=candidate["content"], rewards=[1, 1, 1, 1], task_ids=["16", "71"]
    )
    with session_factory() as session:
        evaluation = learn.record_measured_from_runs(
            session, DEMO_PROJECT_ID, candidate["id"], b, c
        )
    promoted = client.post(
        f"/prompt-versions/{candidate['id']}/promote",
        headers={**auth, **reviewer},
        json={"note": "reviewed transcripts"},
    )
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["status"] == "released"
    assert promoted.json()["reviewer"] == "reviewer_alice"

    bad = client.post(
        f"/prompts/{NAME}/rollback",
        headers={**auth, **reviewer},
        json={"to_version_id": candidate["id"]},
    )
    assert bad.json()["detail"]["reason_code"] == "NOT_A_PREVIOUS_RELEASE"
    rolled = client.post(
        f"/prompts/{NAME}/rollback",
        headers={**auth, **reviewer},
        json={"to_version_id": base["id"], "note": "operator rollback drill"},
    )
    assert rolled.status_code == 200 and rolled.json()["status"] == "released"

    history = client.get(f"/prompts/{NAME}/history", headers=auth).json()
    assert [e["action"] for e in history["events"]] == ["promote", "rollback"]
    assert history["events"][0]["evaluation_id"] == evaluation.id
    assert history["events"][0]["from_version_id"] == base["id"]
    statuses = {v["id"]: v["status"] for v in history["versions"]}
    assert statuses == {base["id"]: "released", candidate["id"]: "superseded"}
    assert (
        history["versions"][1]["content_sha256"]
        == hashlib.sha256(content_of(session_factory, candidate["id"]).encode()).hexdigest()
    )


def test_agent_prompt_file_must_extend_the_official_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus_demo.tau2_adapter import agent_prompt

    official = "# Retail agent policy\nOfficial text."
    # tau2 may append language guidance after the policy; it must be preserved verbatim.
    built = official + "\n\nRespond in English."
    addendum = "\n\n" + learn.GUIDANCE_HEADER + "\n- guidance"
    monkeypatch.delenv("ARGUS_TAU2_AGENT_PROMPT_FILE", raising=False)
    assert agent_prompt(built, official) == built
    extended = tmp_path / "candidate.md"
    extended.write_text(official + addendum)
    monkeypatch.setenv("ARGUS_TAU2_AGENT_PROMPT_FILE", str(extended))
    assert agent_prompt(built, official) == built + addendum
    rewritten = tmp_path / "rewritten.md"
    rewritten.write_text("# Retail agent policy\nWeakened text." + addendum)
    monkeypatch.setenv("ARGUS_TAU2_AGENT_PROMPT_FILE", str(rewritten))
    with pytest.raises(ValueError):
        agent_prompt(built, official)
    monkeypatch.setenv("ARGUS_TAU2_AGENT_PROMPT_FILE", str(extended))
    with pytest.raises(ValueError):
        agent_prompt("# A different policy", official)


def test_import_rejects_directories_that_are_not_runs(
    session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    shutil.copytree(PILOT / "guard_on", tmp_path / "guard_on")
    with session_factory() as session, pytest.raises(learn.LearnError) as exc:
        learn.import_run(session, DEMO_PROJECT_ID, tmp_path)
    assert exc.value.reason_code == "NOT_A_RUN_DIRECTORY"
