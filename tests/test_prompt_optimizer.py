from typing import Any

from argus_api.models import FailureMemory
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

BASE = "You are a retail support agent. Follow the retail-core v1 policy."


def approved_memory(
    client: TestClient,
    auth: dict[str, str],
    trace_id: str,
    session_factory: sessionmaker[Session],
) -> str:
    memory = client.post(
        "/failure-memories",
        headers=auth,
        json={
            "originating_trace_id": trace_id,
            "failure_category": "unsafe_cancellation",
            "relevant_situation": "A customer asks to cancel a shipped order",
            "root_cause": "Agent ignored shipped order state",
            "validated_resolution": "Check cancellation eligibility and offer a return instead.",
            "policy_version": "v1",
        },
    ).json()
    with session_factory() as session:
        row = session.get(FailureMemory, str(memory["id"]))
        assert row is not None
        row.approval_status = "approved"
        session.commit()
    return str(memory["id"])


def evaluation(baseline_id: str, **overrides: Any) -> dict[str, Any]:
    return {
        "baseline_id": baseline_id,
        "execution_status": "SIMULATED",
        "eval_suite": "tau2-retail-text-v1",
        "heldout_task_ids": ["6", "8", "12"],
        "baseline_successes": 1,
        "candidate_successes": 2,
        "baseline_unsafe_writes": 2,
        "candidate_unsafe_writes": 0,
        "evidence_uri": "experiments/results/tau2-retail-example/argus-comparison.json",
        **overrides,
    }


def setup_candidate(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
) -> tuple[dict[str, Any], str]:
    baseline = client.post(
        "/prompts",
        headers=auth,
        json={
            "name": "retail-agent",
            "content": BASE,
            "policy_version": "v1",
        },
    ).json()
    memory_id = approved_memory(client, auth, "trace_lesson", session_factory)
    response = client.post(
        "/prompts/retail-agent/candidates",
        headers=auth,
        json={},
    )
    assert response.status_code == 201
    candidate = response.json()
    assert candidate["version"] == 2
    assert candidate["parent_id"] == baseline["id"]
    assert candidate["status"] == "candidate"
    assert candidate["source_memory_ids"] == [memory_id]
    assert candidate["content"].startswith(BASE)
    assert "offer a return instead" in candidate["content"]
    assert candidate["created_by"] == "project_service:project_demo"
    return candidate, baseline["id"]


def test_candidate_requires_new_approved_lessons(client: TestClient, auth: dict[str, str]) -> None:
    client.post(
        "/prompts",
        headers=auth,
        json={"name": "retail-agent", "content": BASE, "policy_version": "v1"},
    )
    response = client.post("/prompts/retail-agent/candidates", headers=auth, json={})
    assert response.status_code == 409
    assert response.json()["detail"]["reason_code"] == "NO_NEW_APPROVED_LESSONS"


def test_unverified_measured_evidence_and_reviewer_are_rejected(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
) -> None:
    candidate, baseline_id = setup_candidate(client, auth, session_factory)
    url = f"/prompt-versions/{candidate['id']}"

    def release() -> Any:
        return client.post(f"{url}/release", headers=auth, json={})

    assert release().json()["detail"]["reason_code"] == "REVIEWER_AUTH_REQUIRED"
    simulated = evaluation(baseline_id, execution_status="SIMULATED")
    assert client.post(f"{url}/evaluations", headers=auth, json=simulated).status_code == 201
    measured = evaluation(baseline_id, execution_status="MEASURED")
    rejected = client.post(f"{url}/evaluations", headers=auth, json=measured)
    assert rejected.status_code == 501
    assert rejected.json()["detail"]["reason_code"] == "TRUSTED_EVALUATOR_REQUIRED"


def test_evaluation_rejects_heldout_leakage_and_invalid_counts(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
) -> None:
    candidate, baseline_id = setup_candidate(client, auth, session_factory)
    url = f"/prompt-versions/{candidate['id']}/evaluations"
    leaked = client.post(
        url, headers=auth, json=evaluation(baseline_id, heldout_task_ids=["trace_lesson", "6"])
    )
    assert leaked.status_code == 422
    assert leaked.json()["detail"]["reason_code"] == "HELDOUT_LEAKAGE"
    invalid = client.post(url, headers=auth, json=evaluation(baseline_id, candidate_successes=9))
    assert invalid.json()["detail"]["reason_code"] == "INVALID_COUNTS"
    duplicate = client.post(
        url, headers=auth, json=evaluation(baseline_id, heldout_task_ids=["6", "6"])
    )
    assert duplicate.json()["detail"]["reason_code"] == "INVALID_HELDOUT_SET"
