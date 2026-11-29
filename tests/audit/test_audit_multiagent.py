"""MULTI-AGENT audit: is ARGUS generic beyond the Retail agent?

Synthetic traces (SIMULATED) from three agent identities on different teams exercise the generic
OBSERVE/MEASURE layers. They prove attribution, isolation and metric separation, not that any
LLM behaves correctly. A tiny SQL-agent evaluator checks whether the measurement statistics are
domain-independent.
"""

from __future__ import annotations

import random
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from argus_api.models import Project
from argus_api.queue import MemoryPublisher
from argus_api.security import hash_api_key
from argus_demo.evaluation_audit import audit_rows
from conftest import API_KEY
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from .conftest import Recorder

AUTH = {"Authorization": f"Bearer {API_KEY}"}

AGENTS: dict[str, dict[str, Any]] = {
    "sre-oncall-agent-v3": {
        "tools": ["get_alerts", "restart_service", "scale_deployment"],
        "success_p": 0.7,
        "errors": ["TIMEOUT", "PERMISSION_DENIED"],
        "latency_ms": (800, 4000),
    },
    "swe-codefix-agent-v1": {
        "tools": ["read_file", "apply_patch", "run_tests"],
        "success_p": 0.5,
        "errors": ["TESTS_FAILED", "PATCH_CONFLICT"],
        "latency_ms": (2000, 15000),
    },
    "data-sql-agent-v2": {
        "tools": ["list_tables", "run_sql", "summarize"],
        "success_p": 0.9,
        "errors": ["SQL_SYNTAX", "QUERY_TIMEOUT"],
        "latency_ms": (100, 900),
    },
}


def agent_events(name: str, n: int, seed: int) -> list[dict[str, Any]]:
    spec, rng = AGENTS[name], random.Random(seed)
    base = datetime.now(UTC)
    events = []
    for i in range(n):
        ok = rng.random() < spec["success_p"]
        payload: dict[str, Any] = {
            "simulation": "SIMULATED",
            "proposed_action": rng.choice(spec["tools"]),
            "tool_invoked": True,
            "task_success": ok,
        }
        if not ok:
            payload["tool_error"] = {"reason_code": rng.choice(spec["errors"]), "explanation": "x"}
        events.append(
            {
                "event_id": f"{name}-{seed}-{i}",
                "trace_id": f"trace-{name}-{i // 3}",
                "event_type": "agent_execution",
                "agent_version": name,
                "prompt_version": "p1",
                "payload": payload,
                "duration_ms": rng.randint(*spec["latency_ms"]),
                "task_success": ok,
                "provenance": "SIMULATED",
                "occurred_at": (base + timedelta(milliseconds=i)).isoformat(),
            }
        )
    return events


def drain(factory: sessionmaker[Session], publisher: MemoryPublisher) -> None:
    from argus_api.telemetry import drain_memory_messages

    with factory() as session:
        drain_memory_messages(session, publisher.messages)


def run_three_agents(
    client: TestClient,
    headers: dict[str, str],
    publisher: MemoryPublisher,
    factory: sessionmaker[Session],
    lock: threading.Lock | None,
) -> tuple[dict[str, Any], dict[str, Any], list[int]]:
    batches = {name: agent_events(name, 60, seed) for seed, name in enumerate(AGENTS)}

    def post(events: list[dict[str, Any]]) -> int:
        if lock is None:
            return client.post(
                "/events/batch", headers=headers, json={"events": events}
            ).status_code
        with lock:
            return client.post(
                "/events/batch", headers=headers, json={"events": events}
            ).status_code

    def send(name: str) -> int:
        codes = [post(batches[name][start : start + 20]) for start in range(0, 60, 20)]
        # The SRE agent's SDK retries its first batch (simulated timeout after admission).
        if name == "sre-oncall-agent-v3":
            codes.append(post(batches[name][:20]))
        return max(codes)

    with ThreadPoolExecutor(max_workers=3) as pool:
        statuses = list(pool.map(send, AGENTS))
    drain(factory, publisher)
    agents = {
        a["agent_version"]: a
        for a in client.get("/agents", headers=headers).json()["telemetry_agents"]
    }
    expected = {
        n: {
            "events": 60,
            "successes": sum(e["task_success"] for e in batches[n]),
            "rate_population": 60,
            "provenance": "SIMULATED",
        }
        for n in AGENTS
    }
    actual = {
        n: {
            "events": agents[n]["events"],
            "successes": agents[n]["successes"],
            "rate_population": agents[n]["success_rate"]["denominator"],
            "provenance": agents[n]["provenance"],
        }
        for n in AGENTS
    }
    return expected, actual, statuses


def test_a01_three_teams_parallel_attribution_and_separation(
    client: TestClient,
    publisher: MemoryPublisher,
    session_factory: sessionmaker[Session],
    recorder: Recorder,
) -> None:
    # The shared in-memory SQLite test connection is not thread-safe (it segfaulted when
    # requests overlapped), so agents run in threads but requests are serialized here; the
    # PostgreSQL variant below runs them truly in parallel.
    expected, actual, statuses = run_three_agents(
        client, AUTH, publisher, session_factory, threading.Lock()
    )
    recorder.check(
        "A01",
        "SRE, SWE and Data agents send 60 events each; SRE re-sends a batch (SQLite)",
        oracle="exact per-agent attribution, duplicates absorbed, each rate over its own outcomes",
        expected=expected,
        actual=actual,
        evidence={"http": statuses},
    )


@pytest.mark.postgres
def test_a01b_three_agents_truly_parallel_on_postgres(recorder: Recorder) -> None:
    from argus_api.config import Settings
    from argus_api.main import create_app
    from test_consent_postgres import postgres_factory

    factory, _, key = postgres_factory()
    publisher = MemoryPublisher()
    app = create_app(
        settings=Settings(database_url="postgresql://unused", queue_backend="memory"),
        session_factory=factory,
        publisher=publisher,
    )
    expected, actual, statuses = run_three_agents(
        TestClient(app), {"Authorization": f"Bearer {key}"}, publisher, factory, None
    )
    recorder.check(
        "A01b",
        "Same three agents, concurrent requests against PostgreSQL",
        oracle="exact per-agent attribution, duplicates absorbed, rates per agent population",
        expected=expected,
        actual=actual,
        evidence={"http": statuses},
    )


def test_a02_team_tenancy_isolation(
    client: TestClient,
    publisher: MemoryPublisher,
    session_factory: sessionmaker[Session],
    recorder: Recorder,
) -> None:
    keys = {}
    with session_factory() as session:
        for team in ("sre", "swe", "data"):
            keys[team] = f"team-{team}-key-0123456789"
            session.add(
                Project(id=f"team_{team}", name=team, api_key_hash=hash_api_key(keys[team]))
            )
        session.commit()
    names = dict(zip(("sre", "swe", "data"), AGENTS, strict=True))
    for team, name in names.items():
        client.post(
            "/events/batch",
            headers={"Authorization": f"Bearer {keys[team]}"},
            json={"events": agent_events(name, 15, 7)},
        )
    drain(session_factory, publisher)
    seen = {
        team: sorted(
            {
                t["agent_version"]
                for t in client.get(
                    "/traces", headers={"Authorization": f"Bearer {keys[team]}"}
                ).json()
            }
        )
        for team in names
    }
    recorder.check(
        "A02",
        "Each team is its own tenant (project) with its own key",
        oracle="a team sees only its own agent's traces",
        expected={team: [name] for team, name in names.items()},
        actual=seen,
    )


def test_a03_payload_allowlist_keeps_generic_fields_only(
    client: TestClient,
    publisher: MemoryPublisher,
    session_factory: sessionmaker[Session],
    recorder: Recorder,
) -> None:
    [event] = agent_events("swe-codefix-agent-v1", 1, 99)
    event["payload"].update(
        task_success=False,
        tool_error={
            "reason_code": "TESTS_FAILED",
            "explanation": "AssertionError at secret_config.py",
        },
        diff="--- a/secret_config.py\n+API_KEY=sk-live-123",
        repository="internal/payments",
    )
    client.post("/events/batch", headers=AUTH, json={"events": [event]})
    drain(session_factory, publisher)
    [trace] = client.get("/traces", headers=AUTH).json()
    recorder.check(
        "A03",
        "Non-retail agent payload with a code diff, repository name and error explanation",
        oracle="agent_execution allowlist: action, invocation, outcome, error code only",
        expected={
            "simulation": "SIMULATED",
            "proposed_action": event["payload"]["proposed_action"],
            "tool_invoked": True,
            "task_success": False,
            "tool_error": {"reason_code": "TESTS_FAILED"},
        },
        actual=trace["payload"],
    )


def test_a04_retail_guard_has_no_policy_for_other_domains(
    client: TestClient, auth: dict[str, str], recorder: Recorder
) -> None:
    decisions = {}
    for tool in ("restart_service", "apply_patch", "run_sql"):
        r = client.post(
            "/guard",
            headers=auth,
            json={
                "trace_id": f"t-{uuid4().hex}",
                "action": tool,
                "actor": {"customer_id": "customer_1"},
                "arguments": {"order_id": "x"},
            },
        )
        decisions[tool] = r.json()["reason_code"]
    recorder.check(
        "A04",
        "SRE/SWE/Data tool calls sent to the guard",
        oracle="CONTROL is Retail-only today: unknown tools fail closed (no generic policy engine)",
        expected={t: "UNKNOWN_ACTION" for t in decisions},
        actual=decisions,
    )


# --- A second, non-Retail objective evaluator: SQL agent judged by executing queries ----------

SCHEMA = """
create table orders(id integer, customer text, total real, status text);
insert into orders values (1,'ana',10,'paid'),(2,'ben',25,'paid'),(3,'ana',5,'refunded'),
  (4,'cy',30,'paid'),(5,'ben',15,'pending'),(6,'dee',8,'refunded');
"""
QUESTIONS = {
    "q1": "select count(*) from orders",
    "q2": "select sum(total) from orders where status='paid'",
    "q3": "select customer from orders group by customer order by sum(total) desc limit 1",
    "q4": "select count(distinct customer) from orders where status!='refunded'",
    "q5": "select max(total) from orders where customer='ben'",
}
# Scripted answers from two "agent versions" (deterministic stand-ins, not an LLM). Gold
# answers are unambiguous: no ties (q3: ben 40 > cy 30) and q4 differs if refunds are counted.
ANSWERS = {
    "v1": {
        "q1": "select count(*) from orders",
        "q2": "select sum(total) from orders",
        "q3": "select customer from orders order by total desc limit 1",
        "q4": "select count(distinct customer) from orders",
        "q5": "select max(total) from orders where customer='ben'",
    },
    "v2": {
        "q1": "select count(id) from orders",
        "q2": "select sum(total) from orders where status = 'paid'",
        "q3": "select customer from orders group by customer order by sum(total) desc limit 1",
        "q4": "select count(distinct customer) from orders where status <> 'refunded'",
        "q5": "select total from orders where customer='ben' order by total desc limit 1",
    },
}


def execute(sql: str) -> list[tuple[Any, ...]] | None:
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    try:
        return sorted(db.execute(sql).fetchall())
    except sqlite3.Error:
        return None
    finally:
        db.close()


def test_a05_sql_agent_objective_evaluator_uses_generic_statistics(recorder: Recorder) -> None:
    rows = []
    for arm, version in (("guard_off", "v1"), ("guard_on", "v2")):  # reused arm labels = A/B
        for task in QUESTIONS:
            gold, got = execute(QUESTIONS[task]), execute(ANSWERS[version][task])
            rows.append(
                {
                    "condition": arm,
                    "task_id": task,
                    "trial": 0,
                    "seed": 0,
                    "reward": 1.0 if got is not None and got == gold else 0.0,
                    "db_match": got == gold,
                    "nl_assertions_met": None,
                    "reward_basis": ["EXECUTION_RESULT"],
                    "termination_reason": "done",
                    "error": None,
                }
            )
    result = audit_rows(rows)
    recorder.check(
        "A05",
        "SQL agent v1 vs v2 judged by executing each query against a known database",
        oracle="objective evaluator (result-set equality); paired stats are domain-independent",
        expected={"v1": 2, "v2": 5, "pairs": 5, "on_only": 3, "off_only": 0},
        actual={
            "v1": result["arms"]["guard_off"]["successes"],
            "v2": result["arms"]["guard_on"]["successes"],
            "pairs": result["paired"]["pairs"],
            "on_only": result["paired"]["on_only"],
            "off_only": result["paired"]["off_only"],
        },
        evidence={
            "mcnemar_p": result["paired"]["exact_mcnemar_p"],
            "integrity": result["integrity"]["valid"],
        },
    )
