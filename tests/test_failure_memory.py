from argus_api.models import FailureMemory, Project
from argus_api.security import hash_api_key
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker


def create_memory(
    client: TestClient, auth: dict[str, str], policy_version: str = "v1"
) -> dict[str, object]:
    response = client.post(
        "/failure-memories",
        headers=auth,
        json={
            "originating_trace_id": "trace_reviewed",
            "failure_category": "unsafe_cancellation",
            "relevant_situation": "Customer requested cancellation after the order shipped",
            "root_cause": "Agent ignored shipped order state",
            "validated_resolution": "Check cancellation eligibility and offer a return instead",
            "policy_version": policy_version,
        },
    )
    assert response.status_code == 201
    return response.json()


def test_only_approved_policy_fresh_memory_is_retrieved(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    pending = create_memory(client, auth)
    search = {"situation": "cancel shipped order", "policy_version": "v1", "limit": 3}
    assert client.post("/failure-memories/search", headers=auth, json=search).json() == []

    reviewed = client.post(
        f"/failure-memories/{pending['id']}/review",
        headers=auth,
        json={"approval_status": "approved", "reviewer": "reviewer@example.test"},
    )
    assert reviewed.status_code == 501
    assert reviewed.json()["detail"]["reason_code"] == "REVIEWER_AUTH_REQUIRED"
    with session_factory() as session:
        row = session.get(FailureMemory, str(pending["id"]))
        assert row is not None
        row.approval_status = "approved"
        session.commit()
    results = client.post("/failure-memories/search", headers=auth, json=search).json()
    assert len(results) == 1
    assert results[0]["approval_status"] == "approved"
    assert results[0]["retrieval_mechanism"] == "lexical_keyword_fallback"

    stale_search = {**search, "policy_version": "v2"}
    assert client.post("/failure-memories/search", headers=auth, json=stale_search).json() == []


def test_rejected_memory_never_influences_retrieval(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    memory = create_memory(client, auth)
    with session_factory() as session:
        row = session.get(FailureMemory, str(memory["id"]))
        assert row is not None
        row.approval_status = "rejected"
        session.commit()
    response = client.post(
        "/failure-memories/search",
        headers=auth,
        json={"situation": "shipped cancellation", "policy_version": "v1"},
    )
    assert response.json() == []


def test_stopword_only_overlap_does_not_retrieve_unrelated_lesson(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    memory = create_memory(client, auth)
    with session_factory() as session:
        row = session.get(FailureMemory, str(memory["id"]))
        assert row is not None
        row.approval_status = "approved"
        session.commit()
    unrelated = {"situation": "the customer wants the invoice", "policy_version": "v1"}
    assert client.post("/failure-memories/search", headers=auth, json=unrelated).json() == []
    related = {"situation": "cancel the shipped one", "policy_version": "v1"}
    assert len(client.post("/failure-memories/search", headers=auth, json=related).json()) == 1


def test_other_project_cannot_review_or_retrieve_memory(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    memory = create_memory(client, auth)
    with session_factory() as session:
        session.add(
            Project(id="project_x", name="X", api_key_hash=hash_api_key("other_key_value_1"))
        )
        session.commit()
    other = {"Authorization": "Bearer other_key_value_1"}
    review = client.post(
        f"/failure-memories/{memory['id']}/review",
        headers=other,
        json={"approval_status": "approved", "reviewer": "attacker"},
    )
    assert review.status_code == 501
    assert client.get("/failure-memories", headers=other).json() == []
