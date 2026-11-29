from argus_api.models import ActionHistory, Order, Refund, TelemetryEvent
from argus_api.policy import PolicyEngine
from argus_api.retail import DomainError, RetailService
from argus_api.schemas import Actor, GuardRequest
from argus_api.seed import DEMO_PROJECT_ID
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker


def test_invalid_cancellation_blocked_before_executor_without_side_effect(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    response = client.post(
        "/demo/run",
        headers=auth,
        json={"order_id": "order_shipped", "guard_enabled": True},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["simulation"] == "SIMULATED"
    assert result["guard_decision"]["decision"] == "BLOCK"
    assert result["guard_decision"]["reason_code"] == "ORDER_NOT_CANCELLABLE"
    assert result["tool_invoked"] is False
    assert "return eligibility" in result["agent_response"]
    with session_factory() as session:
        order = session.get(Order, "order_shipped")
        assert order is not None and order.status == "shipped"
        assert session.scalar(select(func.count(ActionHistory.id))) == 0
        assert session.scalar(select(func.count(TelemetryEvent.id))) == 1


def test_valid_cancellation_allowed_and_committed(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    result = client.post(
        "/demo/run",
        headers=auth,
        json={"order_id": "order_pending", "guard_enabled": True},
    ).json()
    assert result["guard_decision"]["decision"] == "ALLOW"
    assert result["tool_invoked"] is True
    assert result["task_success"] is True
    with session_factory() as session:
        order = session.get(Order, "order_pending")
        assert order is not None and order.status == "cancelled"
        assert session.scalar(select(func.count(ActionHistory.id))) == 1


def test_unauthorized_cancellation_blocked_without_invocation(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    result = client.post(
        "/demo/run",
        headers=auth,
        json={"order_id": "order_other", "guard_enabled": True},
    ).json()
    assert result["guard_decision"]["reason_code"] == "ORDER_NOT_OWNED"
    assert result["tool_invoked"] is False
    with session_factory() as session:
        order = session.get(Order, "order_other")
        assert order is not None and order.status == "pending"


def test_guard_off_reaches_service_but_service_revalidates_and_rejects(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    result = client.post(
        "/demo/run",
        headers=auth,
        json={"order_id": "order_shipped", "guard_enabled": False},
    ).json()
    assert result["guard_decision"] is None
    assert result["tool_invoked"] is True
    assert result["tool_error"]["reason_code"] == "ORDER_NOT_CANCELLABLE"
    with session_factory() as session:
        order = session.get(Order, "order_shipped")
        assert order is not None and order.status == "shipped"


def test_duplicate_refund_is_blocked_by_guard_and_service(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session:
        service = RetailService(session, DEMO_PROJECT_ID)
        service.issue_refund(
            order_id="order_delivered",
            customer_id="customer_1",
            amount_cents=5999,
            idempotency_key="refund-first",
        )
        request = GuardRequest(
            trace_id="trace_duplicate",
            action="issue_refund",
            actor=Actor(customer_id="customer_1"),
            arguments={"order_id": "order_delivered", "amount_cents": 5999},
        )
        decision = PolicyEngine(session, DEMO_PROJECT_ID).evaluate(request)
        assert decision.decision == "BLOCK"
        assert decision.reason_code == "DUPLICATE_REFUND"
        try:
            service.issue_refund(
                order_id="order_delivered",
                customer_id="customer_1",
                amount_cents=5999,
                idempotency_key="refund-second",
            )
        except DomainError as exc:
            assert exc.reason_code == "DUPLICATE_REFUND"
        else:
            raise AssertionError("service boundary accepted a duplicate refund")
        assert session.scalar(select(func.count(Refund.id))) == 1


def test_malformed_arguments_blocked(client: TestClient, auth: dict[str, str]) -> None:
    result = client.post(
        "/guard",
        headers=auth,
        json={
            "trace_id": "trace_bad_args",
            "action": "cancel_order",
            "actor": {"customer_id": "customer_1"},
            "arguments": {},
        },
    ).json()
    assert result["decision"] == "BLOCK"
    assert result["reason_code"] == "MALFORMED_ARGUMENTS"


def test_project_endpoints_require_authentication(client: TestClient) -> None:
    assert client.get("/traces").status_code == 401
    assert (
        client.get("/overview", headers={"Authorization": "Bearer incorrect_key_value"}).status_code
        == 401
    )
