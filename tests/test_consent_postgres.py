import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from argus_api.approvals import ApprovalRepository, VerifiedActor
from argus_api.config import Settings
from argus_api.main import create_app
from argus_api.models import ActionHistory, ActorCredential, Customer, Order, Project
from argus_api.queue import MemoryPublisher
from argus_api.secure_consent import SecureConsentService
from argus_api.security import hash_api_key
from argus_api.telemetry import drain_memory_messages
from argus_demo.secure_demo import run_demo
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

pytestmark = pytest.mark.postgres


def postgres_factory() -> tuple[sessionmaker[Session], str, str]:
    url = os.environ.get("ARGUS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set ARGUS_TEST_DATABASE_URL to run PostgreSQL integration tests")
    engine = create_engine(url, pool_pre_ping=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    project_id = f"project_pg_{uuid4().hex}"
    project_key = f"test-{uuid4().hex}"
    with factory() as session:
        session.add(
            Project(
                id=project_id,
                name="PostgreSQL consent integration test",
                api_key_hash=hash_api_key(project_key),
            )
        )
        session.commit()
    return factory, project_id, project_key


def test_postgres_atomic_claim_allows_exactly_one_concurrent_consumer() -> None:
    factory, project_id, _ = postgres_factory()
    repository = ApprovalRepository(factory, project_id)
    actor = VerifiedActor(project_id, "synthetic_customer", "server_test_credential")
    canonical = '{"action":"cancel_order","arguments":{"order_id":"synthetic-1"}}'
    approval = repository.create(
        approval_id=f"approval_{uuid4().hex}",
        actor=actor,
        conversation_id="pg-conversation",
        action="cancel_order",
        arguments={"order_id": "synthetic-1"},
        canonical_action=canonical,
        confirmation_fingerprint="a" * 64,
        shown_from_index=0,
        initial_status="approved",
        reply_class="AFFIRM",
        reply_index=1,
    )
    start = Barrier(2)

    def claim(index: int) -> str:
        start.wait(timeout=5)
        return repository.claim(
            approval.id,
            f"operation-{index}",
            actor_id=actor.actor_id,
            conversation_id="pg-conversation",
            canonical_action=canonical,
        ).reason_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        reasons = list(pool.map(claim, range(2)))

    assert reasons.count("APPROVAL_CLAIMED") == 1
    assert reasons.count("APPROVAL_ALREADY_CLAIMED") == 1


def test_postgres_claim_rejects_actor_conversation_arguments_and_expiry() -> None:
    factory, project_id, _ = postgres_factory()
    repository = ApprovalRepository(factory, project_id)
    actor = VerifiedActor(project_id, "synthetic_customer", "server_test_credential")
    canonical = '{"action":"cancel_order","arguments":{"order_id":"synthetic-2"}}'
    approval = repository.create(
        approval_id=f"approval_{uuid4().hex}",
        actor=actor,
        conversation_id="bound-conversation",
        action="cancel_order",
        arguments={"order_id": "synthetic-2"},
        canonical_action=canonical,
        confirmation_fingerprint="b" * 64,
        shown_from_index=0,
        initial_status="approved",
        reply_class="AFFIRM",
        reply_index=1,
    )

    def claim(**overrides: str) -> str:
        values = {
            "actor_id": actor.actor_id,
            "conversation_id": "bound-conversation",
            "canonical_action": canonical,
            **overrides,
        }
        return repository.claim(approval.id, f"op-{uuid4().hex}", **values).reason_code

    assert claim(actor_id="other_customer") == "APPROVAL_ACTOR_MISMATCH"
    assert claim(conversation_id="other_conversation") == "APPROVAL_CONVERSATION_MISMATCH"
    assert claim(canonical_action="different") == "APPROVAL_ARGUMENT_MISMATCH"

    expired = repository.create(
        approval_id=f"approval_{uuid4().hex}",
        actor=actor,
        conversation_id="expired-conversation",
        action="cancel_order",
        arguments={"order_id": "synthetic-2"},
        canonical_action=canonical,
        confirmation_fingerprint="c" * 64,
        shown_from_index=0,
        ttl_seconds=-1,
        initial_status="approved",
        reply_class="AFFIRM",
        reply_index=1,
    )
    result = repository.claim(
        expired.id,
        "expired-operation",
        actor_id=actor.actor_id,
        conversation_id="expired-conversation",
        canonical_action=canonical,
    )
    assert result.reason_code == "APPROVAL_EXPIRED"


def test_postgres_concurrent_same_request_executes_business_mutation_once() -> None:
    factory, project_id, _ = postgres_factory()
    customer_id = f"customer_{uuid4().hex[:16]}"
    order_id = f"order_{uuid4().hex[:16]}"
    with factory() as session:
        session.add(
            Customer(
                id=customer_id,
                project_id=project_id,
                email=f"{customer_id}@example.test",
                name="Synthetic PostgreSQL actor",
            )
        )
        session.add(
            Order(
                id=order_id,
                project_id=project_id,
                customer_id=customer_id,
                status="pending",
                total_cents=1234,
            )
        )
        session.commit()

    actor = VerifiedActor(project_id, customer_id, "server_test_credential")
    service = SecureConsentService(factory, project_id, actor)
    proposal = service.propose_cancel("pg-execution-conversation", order_id)
    assert service.reply(proposal.approval_id, proposal.conversation_id, "yes") == "approved"
    start = Barrier(2)

    def execute() -> dict[str, object]:
        start.wait(timeout=5)
        return service.execute(
            approval_id=proposal.approval_id,
            conversation_id=proposal.conversation_id,
            operation_id="pg-stable-operation-0001",
            action="cancel_order",
            arguments={"order_id": order_id},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: execute(), range(2)))

    assert sum(bool(result.get("idempotent_replay")) for result in results) == 1
    with factory() as session:
        order = session.get(Order, order_id)
        assert order is not None and order.status == "cancelled"
        assert (
            session.scalar(
                select(func.count(ActionHistory.id)).where(
                    ActionHistory.project_id == project_id,
                    ActionHistory.idempotency_key == "pg-stable-operation-0001",
                )
            )
            == 1
        )


def test_non_tau2_demo_queues_and_persists_telemetry_in_postgres() -> None:
    factory, project_id, project_key = postgres_factory()
    actor_token = f"actor-{uuid4().hex}"
    customer_id = f"customer_{uuid4().hex[:16]}"
    order_id = f"order_{uuid4().hex[:16]}"
    with factory() as session:
        session.add(
            Customer(
                id=customer_id,
                project_id=project_id,
                email=f"{customer_id}@example.test",
                name="Synthetic PostgreSQL demo actor",
            )
        )
        session.add(
            ActorCredential(
                project_id=project_id,
                actor_id=customer_id,
                credential_hash=hash_api_key(actor_token),
            )
        )
        session.add(
            Order(
                id=order_id,
                project_id=project_id,
                customer_id=customer_id,
                status="pending",
                total_cents=4321,
            )
        )
        session.commit()

    publisher = MemoryPublisher()
    app = create_app(
        settings=Settings(queue_backend="memory", project_api_key="unused-test-setting"),
        session_factory=factory,
        publisher=publisher,
    )
    client = TestClient(app)
    result = run_demo(
        client,
        project_key=project_key,
        actor_token=actor_token,
        order_id=order_id,
        verify_persisted_trace=False,
    )
    with factory() as session:
        assert drain_memory_messages(session, publisher.messages) == 1

    headers = {
        "Authorization": f"Bearer {project_key}",
        "X-Argus-Actor-Token": actor_token,
    }
    traces = client.get("/traces", headers=headers).json()
    persisted = next(row for row in traces if row["event_id"] == result["telemetry_event_id"])
    assert persisted["event_type"] == "secure_consent.execution"
    assert persisted["payload"]["simulation"] == "SIMULATED"
