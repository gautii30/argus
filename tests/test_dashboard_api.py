"""Read-only dashboard endpoints: real persisted rows only, scoped to the caller's project."""

from pathlib import Path

from argus_api import learn
from argus_api.models import Project
from argus_api.security import hash_api_key
from argus_api.seed import DEMO_PROJECT_ID
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

PILOT = Path(__file__).parent / "fixtures" / "learn" / "tau2-retail-pilot-v2-20261029T055555Z"

OTHER = {"Authorization": "Bearer other_project_key"}


def other_project(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        session.add(
            Project(
                id="project_other", name="Other", api_key_hash=hash_api_key("other_project_key")
            )
        )
        session.commit()


def test_agents_and_guard_decisions_reflect_persisted_rows_and_tenancy(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    empty = client.get("/agents", headers=auth).json()
    assert empty == {"telemetry_agents": [], "benchmark_agents": []}
    for order_id in ("order_shipped", "order_other"):
        client.post("/demo/run", headers=auth, json={"order_id": order_id, "guard_enabled": True})
    with session_factory() as session:
        learn.import_run(session, DEMO_PROJECT_ID, PILOT)

    agents = client.get("/agents", headers=auth).json()
    [telemetry] = agents["telemetry_agents"]
    assert telemetry["events"] == 2 and telemetry["events_with_outcome"] == 2
    # The scripted demo is SIMULATED; 2 outcomes are below the minimum sample, so no rate.
    assert telemetry["provenance"] == "SIMULATED"
    assert telemetry["success_rate"] == {
        "value": None,
        "numerator": 0,
        "denominator": 2,
        "status": "INSUFFICIENT_SAMPLE",
    }
    assert {a["agent_id"].rsplit("|", 1)[1] for a in agents["benchmark_agents"]} == {
        "guard_on",
        "guard_off",
    }

    decisions = client.get("/guard-decisions", headers=auth).json()
    assert decisions["facets"]["decision"] == {"BLOCK": 2}
    assert set(decisions["facets"]["reason_code"]) == {
        "ORDER_NOT_CANCELLABLE",
        "ORDER_NOT_OWNED",
    }
    filtered = client.get(
        "/guard-decisions", headers=auth, params={"reason_code": "ORDER_NOT_CANCELLABLE"}
    ).json()["decisions"]
    assert [d["reason_code"] for d in filtered] == ["ORDER_NOT_CANCELLABLE"]

    summary = client.get("/learn/imports", headers=auth).json()[0]["summary"]
    assert summary["official_by_condition"] == {
        "guard_off": {"trials": 4, "scored": 4, "missing": 0, "successes": 3},
        "guard_on": {"trials": 4, "scored": 4, "missing": 0, "successes": 2},
    }

    other_project(session_factory)
    assert client.get("/agents", headers=OTHER).json() == empty
    assert client.get("/guard-decisions", headers=OTHER).json()["decisions"] == []
    assert client.get("/traces", headers=OTHER).json() == []
    assert client.get("/agents").status_code == 401
    assert client.get("/guard-decisions").status_code == 401
