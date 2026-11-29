from datetime import timedelta

import pytest
from argus_api.approvals import VerifiedActor
from argus_api.models import ActionHistory, ActorCredential, ConsentApproval, Order, utcnow
from argus_api.secure_consent import SecureConsentService, SimulatedConsentCrash
from argus_api.security import hash_api_key
from argus_api.seed import DEMO_PROJECT_ID
from argus_api.telemetry import drain_memory_messages
from argus_demo.secure_demo import run_demo
from conftest import API_KEY
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

ACTOR_2_TOKEN = "test_actor_two_token_change_me"


def propose(client: TestClient, auth: dict[str, str], conversation: str = "conversation-1") -> str:
    response = client.post(
        "/consent/proposals",
        headers=auth,
        json={
            "conversation_id": conversation,
            "action": "cancel_order",
            "order_id": "order_pending",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["confirmation"].startswith("Before I make this change")
    assert body["arguments"] == {"order_id": "order_pending"}
    return str(body["approval_id"])


def approve(
    client: TestClient, auth: dict[str, str], approval_id: str, conversation: str = "conversation-1"
) -> None:
    response = client.post(
        f"/consent/proposals/{approval_id}/reply",
        headers=auth,
        json={"conversation_id": conversation, "reply": "yes"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"


def execute_payload(
    conversation: str = "conversation-1", operation_id: str = "operation-secure-0001"
) -> dict[str, object]:
    return {
        "conversation_id": conversation,
        "operation_id": operation_id,
        "action": "cancel_order",
        "arguments": {"order_id": "order_pending"},
    }


def test_approved_action_executes_once_and_same_request_replays(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
) -> None:
    approval_id = propose(client, auth)
    approve(client, auth, approval_id)
    url = f"/consent/proposals/{approval_id}/execute"

    first = client.post(url, headers=auth, json=execute_payload())
    replay = client.post(url, headers=auth, json=execute_payload())

    assert first.status_code == 200
    assert first.json()["status"] == "cancelled"
    assert first.json()["idempotent_replay"] is False
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    with session_factory() as session:
        assert session.scalar(select(func.count(ActionHistory.id))) == 1
        approval = session.get(ConsentApproval, approval_id)
        assert approval is not None and approval.status == "consumed"


def test_altered_arguments_and_cross_conversation_are_rejected(
    client: TestClient, auth: dict[str, str]
) -> None:
    approval_id = propose(client, auth)
    wrong_conversation = client.post(
        f"/consent/proposals/{approval_id}/reply",
        headers=auth,
        json={"conversation_id": "conversation-attacker", "reply": "yes"},
    )
    assert wrong_conversation.status_code == 409
    assert wrong_conversation.json()["detail"]["reason_code"] == ("APPROVAL_CONVERSATION_MISMATCH")

    approve(client, auth, approval_id)
    altered = execute_payload()
    altered["arguments"] = {"order_id": "order_shipped"}
    response = client.post(f"/consent/proposals/{approval_id}/execute", headers=auth, json=altered)
    assert response.status_code == 409
    assert response.json()["detail"]["reason_code"] == "APPROVAL_ARGUMENT_MISMATCH"


def test_operation_id_cannot_be_rebound_to_another_approval(
    client: TestClient, auth: dict[str, str]
) -> None:
    first_id = propose(client, auth, "conversation-operation-a")
    second_id = propose(client, auth, "conversation-operation-b")
    approve(client, auth, first_id, "conversation-operation-a")
    approve(client, auth, second_id, "conversation-operation-b")
    operation_id = "operation-stable-no-rebind-0001"
    first = client.post(
        f"/consent/proposals/{first_id}/execute",
        headers=auth,
        json=execute_payload("conversation-operation-a", operation_id),
    )
    assert first.status_code == 200
    rebound = client.post(
        f"/consent/proposals/{second_id}/execute",
        headers=auth,
        json=execute_payload("conversation-operation-b", operation_id),
    )
    assert rebound.status_code == 409
    assert rebound.json()["detail"]["reason_code"] == "OPERATION_ID_REUSED"


def test_actor_identity_is_server_resolved_and_cross_customer_use_is_rejected(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session:
        session.add(
            ActorCredential(
                project_id=DEMO_PROJECT_ID,
                actor_id="customer_2",
                credential_hash=hash_api_key(ACTOR_2_TOKEN),
            )
        )
        session.commit()

    # The body claims customer_2, but the customer_1 credential remains authoritative.
    guard = client.post(
        "/guard",
        headers=auth,
        json={
            "trace_id": "trace-client-identity",
            "action": "cancel_order",
            "actor": {"customer_id": "customer_2"},
            "arguments": {"order_id": "order_pending"},
        },
    )
    assert guard.status_code == 200
    assert guard.json()["decision"] == "ALLOW"

    approval_id = propose(client, auth)
    actor_2_auth = {**auth, "X-Argus-Actor-Token": ACTOR_2_TOKEN}
    response = client.post(
        f"/consent/proposals/{approval_id}/reply",
        headers=actor_2_auth,
        json={"conversation_id": "conversation-1", "reply": "yes"},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["reason_code"] == "APPROVAL_ACTOR_MISMATCH"

    missing_actor = client.post(
        "/guard",
        headers={"Authorization": f"Bearer {API_KEY}"},
        json={
            "trace_id": "trace-no-actor",
            "action": "cancel_order",
            "actor": {"customer_id": "customer_1"},
            "arguments": {"order_id": "order_pending"},
        },
    )
    assert missing_actor.status_code == 401


def test_denial_and_expiry_fail_closed(
    client: TestClient,
    auth: dict[str, str],
    session_factory: sessionmaker[Session],
) -> None:
    denied_id = propose(client, auth, "conversation-denied")
    denied = client.post(
        f"/consent/proposals/{denied_id}/reply",
        headers=auth,
        json={"conversation_id": "conversation-denied", "reply": "no"},
    )
    assert denied.json()["status"] == "denied"
    response = client.post(
        f"/consent/proposals/{denied_id}/execute",
        headers=auth,
        json=execute_payload("conversation-denied", "operation-denied-0001"),
    )
    assert response.json()["detail"]["reason_code"] == "CONSENT_DECLINED"

    expired_id = propose(client, auth, "conversation-expired")
    approve(client, auth, expired_id, "conversation-expired")
    with session_factory() as session:
        row = session.get(ConsentApproval, expired_id)
        assert row is not None
        row.expires_at = utcnow() - timedelta(seconds=1)
        session.commit()
    response = client.post(
        f"/consent/proposals/{expired_id}/execute",
        headers=auth,
        json=execute_payload("conversation-expired", "operation-expired-0001"),
    )
    assert response.json()["detail"]["reason_code"] == "APPROVAL_EXPIRED"


@pytest.mark.parametrize("failpoint", ["after_claim", "after_business_flush"])
def test_crash_before_commit_rolls_back_claim_and_business_mutation(
    failpoint: str,
    session_factory: sessionmaker[Session],
) -> None:
    actor = VerifiedActor(DEMO_PROJECT_ID, "customer_1", "server_actor_credential")
    service = SecureConsentService(session_factory, DEMO_PROJECT_ID, actor)
    proposal = service.propose_cancel("conversation-crash", "order_pending")
    assert service.reply(proposal.approval_id, "conversation-crash", "yes") == "approved"

    with pytest.raises(SimulatedConsentCrash):
        service.execute(
            approval_id=proposal.approval_id,
            conversation_id="conversation-crash",
            operation_id="operation-crash-0001",
            action="cancel_order",
            arguments={"order_id": "order_pending"},
            failpoint=failpoint,  # type: ignore[arg-type]
        )

    with session_factory() as session:
        approval = session.get(ConsentApproval, proposal.approval_id)
        order = session.get(Order, "order_pending")
        assert approval is not None and approval.status == "approved"
        assert approval.operation_id is None
        assert order is not None and order.status == "pending"
        assert session.scalar(select(func.count(ActionHistory.id))) == 0


def test_independent_non_tau2_demo_uses_pipeline_and_persists_allowlisted_event(
    client: TestClient,
    publisher: object,
    session_factory: sessionmaker[Session],
) -> None:
    from argus_api.models import TelemetryEvent
    from argus_api.queue import MemoryPublisher
    from conftest import ACTOR_TOKEN

    assert isinstance(publisher, MemoryPublisher)
    result = run_demo(
        client,
        project_key=API_KEY,
        actor_token=ACTOR_TOKEN,
        verify_persisted_trace=False,
    )
    assert result["simulation"] == "SIMULATED"
    assert result["first_execution"] == "executed"
    assert result["same_request_retry"] == "idempotent_replay"
    with session_factory() as session:
        assert drain_memory_messages(session, publisher.messages) == 1
        event = session.scalar(
            select(TelemetryEvent).where(TelemetryEvent.event_id == result["telemetry_event_id"])
        )
        assert event is not None
        assert event.payload["simulation"] == "SIMULATED"
        assert event.payload["action"] == "cancel_order"
