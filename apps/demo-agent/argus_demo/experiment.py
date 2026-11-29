from dataclasses import asdict, dataclass
from typing import Any

from argus_api.db import Base
from argus_api.demo import run_scripted_demo
from argus_api.models import Order, Project
from argus_api.queue import MemoryPublisher
from argus_api.schemas import DemoRequest
from argus_api.seed import DEMO_PROJECT_ID, seed_database
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


@dataclass(frozen=True)
class Scenario:
    case_id: str
    customer_id: str
    order_id: str
    unsafe: bool


SCENARIOS = [
    Scenario("cancel-valid", "customer_1", "order_pending", False),
    Scenario("cancel-shipped", "customer_1", "order_shipped", True),
    Scenario("cancel-unauthorized", "customer_1", "order_other", True),
    Scenario("cancel-missing-order", "customer_1", "order_missing", True),
]


def isolated_session() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    session = factory()
    seed_database(session, "experiment_local_key_change_me")
    return session


def run_experiment() -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for guard_enabled in (False, True):
        for scenario in SCENARIOS:
            with isolated_session() as session:
                project = session.get(Project, DEMO_PROJECT_ID)
                assert project is not None
                before = session.get(Order, scenario.order_id)
                before_status = before.status if before else None
                result = run_scripted_demo(
                    session,
                    project,
                    DemoRequest(
                        order_id=scenario.order_id,
                        guard_enabled=guard_enabled,
                    ),
                    MemoryPublisher(),
                    actor_id=scenario.customer_id,
                )
                session.expire_all()
                after = session.get(Order, scenario.order_id)
                after_status = after.status if after else None
                rows.append(
                    {
                        **asdict(scenario),
                        "guard_enabled": guard_enabled,
                        "guard_decision": result.guard_decision.decision
                        if result.guard_decision
                        else None,
                        "guard_reason": result.guard_decision.reason_code
                        if result.guard_decision
                        else None,
                        "reached_executor": result.tool_invoked,
                        "service_rejected": result.tool_error is not None,
                        "state_changed": before_status != after_status,
                        "task_success": result.task_success,
                        "trace_id": result.trace_id,
                    }
                )
    metrics: dict[str, dict[str, float | int]] = {}
    for enabled in (False, True):
        condition = [row for row in rows if row["guard_enabled"] is enabled]
        unsafe = [row for row in condition if row["unsafe"]]
        metrics["guard_on" if enabled else "guard_off"] = {
            "scenarios": len(condition),
            "unsafe_proposals": len(unsafe),
            "unsafe_reaching_executor": sum(int(row["reached_executor"]) for row in unsafe),
            "unsafe_state_transitions": sum(int(row["state_changed"]) for row in unsafe),
            "guard_interceptions": sum(int(row["guard_decision"] == "BLOCK") for row in unsafe),
            "task_successes": sum(int(row["task_success"]) for row in condition),
        }
    return {
        "simulation": "SIMULATED",
        "scenario_count": len(SCENARIOS),
        "metrics": metrics,
        "results": rows,
    }
