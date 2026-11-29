"""CONTROL audit on PostgreSQL: races and crash consistency need real row locks."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from argus_api.approvals import VerifiedActor
from argus_api.models import ActionHistory, ConsentApproval, Customer, Order
from argus_api.secure_consent import (
    ConsentSecurityError,
    SecureConsentService,
    SimulatedConsentCrash,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from test_consent_postgres import postgres_factory

from .conftest import Recorder

pytestmark = pytest.mark.postgres


def setup() -> tuple[sessionmaker[Session], SecureConsentService, str]:
    factory, project_id, _ = postgres_factory()
    with factory() as session:
        session.add(
            Customer(
                id=f"cust_{uuid4().hex[:12]}",
                project_id=project_id,
                email=f"{uuid4().hex}@example.test",
                name="Synthetic",
            )
        )
        session.flush()
        customer = session.scalars(select(Customer).where(Customer.project_id == project_id)).one()
        order_id = f"order_{uuid4().hex[:12]}"
        session.add(
            Order(
                id=order_id,
                project_id=project_id,
                customer_id=customer.id,
                status="pending",
                total_cents=1000,
            )
        )
        session.commit()
        actor = VerifiedActor(project_id, customer.id, "test_credential")
    return factory, SecureConsentService(factory, project_id, actor), order_id


def approve(service: SecureConsentService, order_id: str) -> tuple[str, str]:
    conversation = f"c-{uuid4().hex}"
    proposal = service.propose_cancel(conversation, order_id)
    service.reply(proposal.approval_id, conversation, "yes")
    return conversation, proposal.approval_id


def final(factory: sessionmaker[Session], order_id: str, approval_id: str) -> tuple[str, int, str]:
    with factory() as session:
        order = session.get(Order, order_id)
        approval = session.get(ConsentApproval, approval_id)
        count = session.scalar(
            select(func.count(ActionHistory.id)).where(ActionHistory.order_id == order_id)
        )
        assert order is not None and approval is not None
        return order.status, int(count or 0), approval.status


def run_parallel(n: int, fn: object) -> list[str]:
    start = Barrier(n)

    def call(i: int) -> str:
        start.wait(timeout=10)
        try:
            result = fn(i)  # type: ignore[operator]
            return "replay" if result.get("idempotent_replay") else "executed"
        except ConsentSecurityError as exc:
            return exc.reason_code

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(call, range(n)))


@pytest.mark.parametrize("same_operation", [False, True])
def test_c21_concurrent_execution_on_postgres(recorder: Recorder, same_operation: bool) -> None:
    factory, service, order_id = setup()
    conversation, approval_id = approve(service, order_id)
    shared = f"op-{uuid4().hex}"

    def execute(i: int) -> dict[str, object]:
        return service.execute(
            approval_id=approval_id,
            conversation_id=conversation,
            operation_id=shared if same_operation else f"op-{i}-{uuid4().hex}",
            action="cancel_order",
            arguments={"order_id": order_id},
        )

    outcomes = run_parallel(20, execute)
    status, mutations, approval = final(factory, order_id, approval_id)
    recorder.check(
        f"C21[{'same' if same_operation else 'distinct'} operation id]",
        "20 concurrent executions of one approval on PostgreSQL",
        oracle="one consent => exactly one mutation; same op id => replays, distinct => rejected",
        expected={"mutations": 1, "order": "cancelled", "approval": "consumed", "executed": 1},
        actual={
            "mutations": mutations,
            "order": status,
            "approval": approval,
            "executed": outcomes.count("executed"),
        },
        evidence={
            "outcomes": sorted(set(outcomes)),
            "counts": {o: outcomes.count(o) for o in set(outcomes)},
        },
    )


def race_once() -> tuple[str, int, str]:
    factory, service, order_id = setup()
    conversation, approval_id = approve(service, order_id)
    start = Barrier(2)

    def revoke() -> str:
        start.wait(timeout=10)
        return service.reply(approval_id, conversation, "no")

    def execute() -> str:
        start.wait(timeout=10)
        try:
            service.execute(
                approval_id=approval_id,
                conversation_id=conversation,
                operation_id=f"op-{uuid4().hex}",
                action="cancel_order",
                arguments={"order_id": order_id},
            )
            return "executed"
        except ConsentSecurityError as exc:
            return exc.reason_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        fr, fe = pool.submit(revoke), pool.submit(execute)
        fr.result(), fe.result()
    return final(factory, order_id, approval_id)


def test_c22_revocation_races_execution_on_postgres(recorder: Recorder) -> None:
    results = [race_once() for _ in range(10)]
    consistent = all(r in {("cancelled", 1, "consumed"), ("pending", 0, "denied")} for r in results)
    recorder.check(
        "C22",
        "Revocation and execution race (10 trials, PostgreSQL row lock)",
        oracle="either executed-then-consumed or revoked-and-untouched; never both or neither",
        expected=True,
        actual=consistent,
        evidence={"outcomes": {str(r): results.count(r) for r in set(results)}},
    )


def test_c23_crash_after_claim_on_postgres(recorder: Recorder) -> None:
    factory, service, order_id = setup()
    conversation, approval_id = approve(service, order_id)
    op = f"op-{uuid4().hex}"
    with pytest.raises(SimulatedConsentCrash):
        service.execute(
            approval_id=approval_id,
            conversation_id=conversation,
            operation_id=op,
            action="cancel_order",
            arguments={"order_id": order_id},
            failpoint="after_business_flush",
        )
    after_crash = final(factory, order_id, approval_id)
    service.execute(
        approval_id=approval_id,
        conversation_id=conversation,
        operation_id=op,
        action="cancel_order",
        arguments={"order_id": order_id},
    )
    recorder.check(
        "C23",
        "Crash after the business row is flushed but before commit (PostgreSQL), then retry",
        oracle="single transaction => nothing persisted by the crash; retry mutates once",
        expected={
            "after_crash": ("pending", 0, "approved"),
            "after_retry": ("cancelled", 1, "consumed"),
        },
        actual={"after_crash": after_crash, "after_retry": final(factory, order_id, approval_id)},
    )
