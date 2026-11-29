"""External judge-calibration import and API (HISTORICAL EXTERNAL AGENT TRAJECTORIES).

Uses the real committed stage-2 files; tampered copies are written to tmp_path only."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from argus_api.external_eval import ExternalImportError, import_calibration
from argus_api.models import (
    ExternalJudgeCalibration,
    ExternalJudgeCase,
    Project,
)
from argus_api.security import hash_api_key
from argus_api.seed import DEMO_PROJECT_ID
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

RESULTS = Path(__file__).resolve().parents[1] / "experiments/swe-judge-calibration/results"
PLAN = RESULTS / "frozen-plan-20261030.json"
RUN = RESULTS / "stage2-run-20261030.json"
ANALYSIS = RESULTS / "stage2-analysis-20261030.json"

pytestmark = pytest.mark.skipif(not ANALYSIS.exists(), reason="stage-2 analysis not present")


def do_import(factory: sessionmaker[Session], **paths: Path) -> ExternalJudgeCalibration:
    with factory() as session:
        return import_calibration(
            session,
            DEMO_PROJECT_ID,
            plan_path=paths.get("plan", PLAN),
            judgments_path=paths.get("judgments", RUN),
            analysis_path=paths.get("analysis", ANALYSIS),
            stage=2,
        )


def counts(factory: sessionmaker[Session]) -> tuple[int, int]:
    with factory() as session:
        return (
            session.scalar(select(func.count()).select_from(ExternalJudgeCalibration)) or 0,
            session.scalar(select(func.count()).select_from(ExternalJudgeCase)) or 0,
        )


def tampered(tmp_path: Path, source: Path, edit: Any) -> Path:
    data = json.loads(source.read_text())
    edit(data)
    out = tmp_path / source.name
    out.write_text(json.dumps(data))
    return out


def test_real_import_recounts_and_is_idempotent(session_factory: sessionmaker[Session]) -> None:
    first = do_import(session_factory)
    second = do_import(session_factory)
    assert first.id == second.id
    assert counts(session_factory) == (1, 300)
    assert first.provenance == "HISTORICAL_EXTERNAL_AGENT_TRAJECTORIES"
    with session_factory() as session:
        cases = session.scalars(select(ExternalJudgeCase)).all()
        assert sum(c.split == "evaluation" for c in cases) == 200
        assert {c.excluded_reason for c in cases} == {None, "LEAK_MARKER", "INVALID_JUDGE_OUTPUT"}
        invalid = [c for c in cases if c.excluded_reason == "INVALID_JUDGE_OUTPUT"]
        assert len(invalid) == 1 and invalid[0].judge_failure is None
        assert invalid[0].judge_reason is None  # unparseable output is not turned into a reason


@pytest.mark.parametrize(
    ("target", "edit", "code"),
    [
        (
            "analysis",
            lambda d: d["judge"]["calibration"]["confusion_matrix"].update(tp=45),
            "RECOUNT_MISMATCH",
        ),
        (
            "analysis",
            lambda d: d["judge"]["evaluation"].update(raw_judge_failure_rate=0.5),
            "RECOUNT_MISMATCH",
        ),
        ("analysis", lambda d: d.update(rubric_sha256="0" * 64), "RUBRIC_MISMATCH"),
        ("analysis", lambda d: d.update(provenance="LIVE"), "PROVENANCE"),
        ("analysis", lambda d: d.update(stage=1), "STAGE_MISMATCH"),
        ("judgments", lambda d: d["records"][0].update(split="evaluation"), "SPLIT_MISMATCH"),
        ("judgments", lambda d: d["records"].append(d["records"][0]), "DUPLICATE_ROW"),
        ("judgments", lambda d: d["records"][5].update(judge_failure=None), "RECOUNT_MISMATCH"),
    ],
)
def test_inconsistent_files_are_refused_and_nothing_is_written(
    session_factory: sessionmaker[Session], tmp_path: Path, target: str, edit: Any, code: str
) -> None:
    source = ANALYSIS if target == "analysis" else RUN
    bad = tampered(tmp_path, source, edit)
    with pytest.raises(ExternalImportError) as error:
        do_import(session_factory, **{target: bad})
    assert error.value.reason_code == code
    assert counts(session_factory) == (0, 0)


def test_database_rejects_any_other_provenance(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        session.add(
            ExternalJudgeCalibration(
                project_id=DEMO_PROJECT_ID,
                provenance="LIVE",
                dataset="d",
                dataset_revision="r",
                stage=1,
                judge_model="m",
                rubric_version="v",
                rubric_sha256="s",
                plan_sha256="p",
                analysis_sha256="a",
                judgments_sha256="j",
                status="VALID",
                summary={},
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()


def test_api_lists_results_read_only_and_tenant_scoped(
    client: TestClient, auth: dict[str, str], session_factory: sessionmaker[Session]
) -> None:
    before = {path: client.get(path, headers=auth).json() for path in ("/overview", "/agents")}
    imported = do_import(session_factory)
    listed = client.get("/evaluation/external-calibrations", headers=auth).json()
    assert [c["id"] for c in listed] == [imported.id]
    summary = listed[0]["summary"]
    assert summary["provenance"] == "HISTORICAL_EXTERNAL_AGENT_TRAJECTORIES"
    assert summary["judge"]["evaluation"]["n"] == 199

    base = f"/evaluation/external-calibrations/{imported.id}/cases"
    assert len(client.get(base, headers=auth).json()) == 300
    evaluation = client.get(base, params={"split": "evaluation"}, headers=auth).json()
    assert len(evaluation) == 200
    wrong = client.get(base, params={"outcome": "incorrect"}, headers=auth).json()
    matrix = summary["judge"]["calibration"]["confusion_matrix"]
    eval_matrix = summary["judge"]["evaluation"]["judge_confusion_matrix_vs_hidden_labels"]
    expected_wrong = sum(m["fp"] + m["fn"] for m in (matrix, eval_matrix))
    assert len(wrong) == expected_wrong
    assert len(client.get(base, params={"outcome": "unjudged"}, headers=auth).json()) == 2
    assert client.get(base, params={"split": "bogus"}, headers=auth).status_code == 422
    assert client.post("/evaluation/external-calibrations", headers=auth).status_code == 405

    # Historical external traces never enter ARGUS execution metrics.
    after = {path: client.get(path, headers=auth).json() for path in ("/overview", "/agents")}
    assert after == before

    with session_factory() as session:
        session.add(Project(id="p_other", name="Other", api_key_hash=hash_api_key("other-key-123")))
        session.commit()
    other = {"Authorization": "Bearer other-key-123"}
    assert client.get("/evaluation/external-calibrations", headers=other).json() == []
    assert client.get(base, headers=other).status_code == 404
