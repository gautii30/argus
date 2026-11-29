import pytest
from argus_api.models import ActionHistory, Order, Project
from argus_api.policy import PolicyEngine
from argus_api.retail import DomainError, RetailService
from argus_api.schemas import Actor, GuardRequest
from argus_api.security import hash_api_key
from argus_api.seed import DEMO_PROJECT_ID
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

OTHER_KEY = "other_tenant_api_key_value"


@pytest.fixture
def other_project(session_factory: sessionmaker[Session]) -> str:
    with session_factory() as session:
        session.add(Project(id="project_other", name="Other", api_key_hash=hash_api_key(OTHER_KEY)))
        session.commit()
    return "project_other"


def guard_request(action: str, order_id: str = "order_pending") -> GuardRequest:
    return GuardRequest(
        trace_id="trace_tenant",
        action=action,
        actor=Actor(customer_id="customer_1"),
        arguments={"order_id": order_id},
    )


def test_other_tenant_cannot_see_or_guard_demo_orders(
    session_factory: sessionmaker[Session], other_project: str
) -> None:
    with session_factory() as session:
        decision = PolicyEngine(session, other_project).evaluate(guard_request("cancel_order"))
    # Same answer as a nonexistent order: no cross-tenant existence oracle.
    assert decision.decision == "BLOCK"
    assert decision.reason_code == "ORDER_NOT_FOUND"


def test_other_tenant_cannot_mutate_demo_orders_with_guard_off(
    client: TestClient, session_factory: sessionmaker[Session], other_project: str
) -> None:
    response = client.post(
        "/demo/run",
        headers={"Authorization": f"Bearer {OTHER_KEY}"},
        json={"order_id": "order_pending", "guard_enabled": False},
    )
    assert response.status_code == 401
    with session_factory() as session:
        order = session.get(Order, "order_pending")
        assert order is not None and order.status == "pending"
        assert session.scalar(select(func.count(ActionHistory.id))) == 0


def test_undeclared_action_fails_closed(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        engine = PolicyEngine(session, DEMO_PROJECT_ID)
        unknown = engine.evaluate(guard_request("delete_order"))
        read = engine.evaluate(guard_request("get_order"))
    assert (unknown.decision, unknown.reason_code) == ("BLOCK", "UNKNOWN_ACTION")
    assert (read.decision, read.reason_code) == ("ALLOW", "READ_ONLY")


def test_idempotency_key_replays_same_operation_only(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session:
        service = RetailService(session, DEMO_PROJECT_ID)
        first = service.cancel_order(
            order_id="order_pending", customer_id="customer_1", idempotency_key="key-1"
        )
        replay = service.cancel_order(
            order_id="order_pending", customer_id="customer_1", idempotency_key="key-1"
        )
        assert first == {"order_id": "order_pending", "status": "cancelled"}
        assert replay == {**first, "idempotent_replay": True}
        with pytest.raises(DomainError) as reused:
            service.issue_refund(
                order_id="order_delivered",
                customer_id="customer_1",
                amount_cents=100,
                idempotency_key="key-1",
            )
        assert reused.value.reason_code == "IDEMPOTENCY_KEY_REUSED"
        assert session.scalar(select(func.count(ActionHistory.id))) == 1
