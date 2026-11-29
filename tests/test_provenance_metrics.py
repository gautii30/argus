"""Regression tests: metric populations are separated by provenance and never combined.

Reproduces the AWS staging defect where the Overview showed "Task success 1.8%" = 1/55: the
denominator counted every event, including 50 that report no outcome and carry no provenance.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from argus_api import provenance
from argus_api.config import get_settings
from argus_api.models import TelemetryEvent
from argus_api.queue import MemoryPublisher
from argus_api.telemetry import drain_memory_messages, sanitize_event_for_queue
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from alembic import command

ROOT = Path(__file__).resolve().parents[1]


def event(
    *,
    task_success: bool | None = None,
    declared: str | None = None,
    event_type: str = "agent_execution",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "event_id": f"event_{uuid4().hex}",
        "trace_id": f"trace_{uuid4().hex}",
        "event_type": event_type,
        "agent_version": "agent-v1",
        "prompt_version": "prompt-v1",
        "payload": payload or {},
        "task_success": task_success,
        "occurred_at": datetime.now(UTC).isoformat(),
    }
    if declared is not None:
        body["provenance"] = declared
    return body


def ingest(
    client: TestClient,
    auth: dict[str, str],
    publisher: MemoryPublisher,
    session_factory: sessionmaker[Session],
    events: list[dict[str, Any]],
) -> None:
    for start in range(0, len(events), 100):
        r = client.post("/events/batch", headers=auth, json={"events": events[start : start + 100]})
        assert r.status_code == 202
    with session_factory() as session:
        drain_memory_messages(session, publisher.messages)


def test_task_success_denominator_excludes_events_without_outcome_and_unlabeled(
    client: TestClient,
    auth: dict[str, str],
    publisher: MemoryPublisher,
    session_factory: sessionmaker[Session],
) -> None:
    # The staging shape: 1 synthetic event with an outcome, 4 without, 50 unlabeled.
    synthetic = [event(task_success=True, declared="SIMULATED")]
    synthetic += [event(declared="SIMULATED") for _ in range(4)]
    unlabeled = [event(event_type="staging.worker_restart_check") for _ in range(50)]
    ingest(client, auth, publisher, session_factory, synthetic + unlabeled)

    populations = client.get("/overview", headers=auth).json()["populations"]
    sim = populations["SIMULATED"]
    assert sim["events"] == 5 and sim["events_with_outcome"] == 1
    assert sim["task_success"] == {
        "value": None,
        "numerator": 1,
        "denominator": 1,
        "status": "INSUFFICIENT_SAMPLE",
    }
    assert populations["UNLABELED"]["events"] == 50
    assert populations["UNLABELED"]["task_success"] is None  # never rated
    assert populations["LIVE"]["task_success"]["status"] == "NOT_MEASURED"


def test_rate_uses_only_outcome_events_once_the_sample_is_large_enough(
    client: TestClient,
    auth: dict[str, str],
    publisher: MemoryPublisher,
    session_factory: sessionmaker[Session],
) -> None:
    outcomes = [event(task_success=i < 7, declared="SIMULATED") for i in range(10)]
    no_outcome = [event(declared="SIMULATED") for _ in range(30)]
    ingest(client, auth, publisher, session_factory, outcomes + no_outcome)
    rate = client.get("/overview", headers=auth).json()["populations"]["SIMULATED"]["task_success"]
    assert rate == {"value": 0.7, "numerator": 7, "denominator": 10, "status": "MEASURED"}


def test_live_and_simulated_populations_are_never_combined(
    client: TestClient,
    auth: dict[str, str],
    publisher: MemoryPublisher,
    session_factory: sessionmaker[Session],
) -> None:
    live = [event(task_success=True, declared="LIVE") for _ in range(10)]
    simulated = [event(task_success=False, declared="SIMULATED") for _ in range(12)]
    ingest(client, auth, publisher, session_factory, live + simulated)
    populations = client.get("/overview", headers=auth).json()["populations"]
    assert populations["LIVE"]["task_success"]["value"] == 1.0
    assert populations["LIVE"]["task_success"]["denominator"] == 10
    assert populations["SIMULATED"]["task_success"]["value"] == 0.0
    assert populations["SIMULATED"]["task_success"]["denominator"] == 12
    agents = client.get("/agents", headers=auth).json()["telemetry_agents"]
    assert {(a["provenance"], a["events"]) for a in agents} == {("LIVE", 10), ("SIMULATED", 12)}
    live_traces = client.get("/traces", headers=auth, params={"provenance": "LIVE"}).json()
    assert len(live_traces) == 10 and {t["provenance"] for t in live_traces} == {"LIVE"}


@pytest.mark.parametrize(
    ("declared", "payload", "expected"),
    [
        (None, {}, "UNLABELED"),
        ("LIVE", {}, "LIVE"),
        ("SIMULATED", {}, "SIMULATED"),
        ("LIVE", {"simulation": "SIMULATED"}, "SIMULATED"),  # a simulated marker always wins
        ("UNLABELED", {"simulation": "SIMULATED"}, "SIMULATED"),
    ],
)
def test_provenance_resolution(
    declared: str | None, payload: dict[str, Any], expected: str
) -> None:
    assert provenance.resolve(declared, payload) == expected


def test_simulated_marker_survives_when_allowlist_drops_unknown_payload() -> None:
    raw = event(event_type="staging.unknown_family", payload={"simulation": "SIMULATED"})
    sanitized = sanitize_event_for_queue(raw)
    assert sanitized["payload"] == {}
    assert sanitized["provenance"] == "SIMULATED"


def test_guard_decisions_carry_provenance_and_small_samples_are_not_rated(
    client: TestClient, auth: dict[str, str]
) -> None:
    for order_id in ("order_shipped", "order_other", "order_delivered"):
        client.post("/demo/run", headers=auth, json={"order_id": order_id, "guard_enabled": True})
    guard_body = {
        "trace_id": "trace_live_call",
        "action": "cancel_order",
        "actor": {"customer_id": "customer_1"},
        "arguments": {"order_id": "order_other"},
    }
    assert client.post("/guard", headers=auth, json=guard_body).status_code == 200
    live = {**guard_body, "trace_id": "trace_live_declared", "provenance": "LIVE"}
    assert client.post("/guard", headers=auth, json=live).status_code == 200

    facets = client.get("/guard-decisions", headers=auth).json()["facets"]["provenance"]
    assert facets == {"SIMULATED": 3, "UNLABELED": 1, "LIVE": 1}
    populations = client.get("/overview", headers=auth).json()["populations"]
    sim = populations["SIMULATED"]
    assert (sim["guard_decisions"], sim["guard_blocks"]) == (3, 3)
    assert sim["guard_block_rate"]["status"] == "INSUFFICIENT_SAMPLE"
    assert sim["guard_block_rate"]["value"] is None  # 3/3 is never shown as a "rate"
    assert populations["UNLABELED"]["guard_block_rate"] is None


def test_migration_0007_backfills_conservatively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{tmp_path / 'backfill.db'}"
    monkeypatch.setenv("ARGUS_DATABASE_URL", url)
    get_settings.cache_clear()
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    try:
        command.upgrade(config, "0006")
        engine = sa.create_engine(url)
        now = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            conn.execute(sa.text("insert into projects values ('p', 'P', 'h', :now)"), {"now": now})
            rows = [
                ("e1", "t_sim", '{"simulation": "SIMULATED"}'),
                ("e2", "t_unknown", "{}"),
            ]
            for event_id, trace_id, payload in rows:
                conn.execute(
                    sa.text(
                        "insert into telemetry_events (id, project_id, event_id, trace_id, "
                        "event_type, agent_version, prompt_version, payload, occurred_at, "
                        "created_at) values (:id, 'p', :id, :trace, 'x', 'a', 'p', :payload, "
                        ":now, :now)"
                    ),
                    {"id": event_id, "trace": trace_id, "payload": payload, "now": now},
                )
            for decision_id, trace_id in (("d1", "t_sim"), ("d2", "t_unknown")):
                conn.execute(
                    sa.text(
                        "insert into guard_decisions (id, project_id, trace_id, action, decision, "
                        "reason_code, explanation, policy_id, policy_version, "
                        "arguments_redacted, created_at) values (:id, 'p', :trace, 'cancel_order',"
                        " 'BLOCK', 'R', 'E', 'retail-core', 'v1', '{}', :now)"
                    ),
                    {"id": decision_id, "trace": trace_id, "now": now},
                )
        engine.dispose()
        command.upgrade(config, "0007")
        engine = sa.create_engine(url)
        with engine.connect() as conn:
            events = {
                r[0]: r[1]
                for r in conn.execute(sa.text("select id, provenance from telemetry_events"))
            }
            decisions = {
                r[0]: r[1]
                for r in conn.execute(sa.text("select id, provenance from guard_decisions"))
            }
        engine.dispose()
    finally:
        get_settings.cache_clear()
    assert events == {"e1": "SIMULATED", "e2": "UNLABELED"}
    assert decisions == {"d1": "SIMULATED", "d2": "UNLABELED"}  # nothing becomes LIVE


def test_model_default_is_unlabeled(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        row = TelemetryEvent(
            project_id="project_demo",
            event_id="e",
            trace_id="t",
            event_type="x",
            agent_version="a",
            prompt_version="p",
            payload={},
            occurred_at=datetime.now(UTC),
        )
        session.add(row)
        session.commit()
        assert row.provenance == "UNLABELED"
