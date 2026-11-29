"""Import an external judge-calibration study (HISTORICAL EXTERNAL AGENT TRAJECTORIES).

Operator CLI only; the API never reads a filesystem path. The import is refused unless the plan,
the judgment run and the analysis agree with each other, and unless the server's own recount of
the confusion matrices and rates from the per-case rows equals the analysis. Rows are third-party
recorded runs scored by their own hidden tests, so they never enter telemetry, guard decisions,
Overview or Agents. Trajectory text is never stored.

    python -m argus_api.external_eval import --plan P --judgments J --analysis A --stage N
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from argus_api.models import (
    EXTERNAL_PROVENANCE,
    ExternalJudgeCalibration,
    ExternalJudgeCase,
)


class ExternalImportError(ValueError):
    def __init__(self, reason_code: str, explanation: str) -> None:
        super().__init__(f"{reason_code}: {explanation}")
        self.reason_code = reason_code


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _matrix(pairs: list[tuple[bool, bool]]) -> dict[str, int]:
    return {
        "tp": sum(j and t for j, t in pairs),
        "fp": sum(j and not t for j, t in pairs),
        "tn": sum(not j and not t for j, t in pairs),
        "fn": sum(not j and t for j, t in pairs),
    }


def _close(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is b
    return math.isclose(a, b, rel_tol=0, abs_tol=1e-9)


def import_calibration(
    session: Session,
    project_id: str,
    *,
    plan_path: Path,
    judgments_path: Path,
    analysis_path: Path,
    stage: int,
) -> ExternalJudgeCalibration:
    plan = json.loads(plan_path.read_text())
    run = json.loads(judgments_path.read_text())
    analysis = json.loads(analysis_path.read_text())
    analysis_sha = _sha256(analysis_path)

    existing = session.scalar(
        select(ExternalJudgeCalibration).where(
            ExternalJudgeCalibration.project_id == project_id,
            ExternalJudgeCalibration.analysis_sha256 == analysis_sha,
        )
    )
    if existing is not None:
        return existing

    summary = run["summary"]
    for name, source in (("plan", plan), ("judgments", summary), ("analysis", analysis)):
        if source.get("provenance") != EXTERNAL_PROVENANCE:
            raise ExternalImportError("PROVENANCE", f"{name} is not {EXTERNAL_PROVENANCE}")
    rubric = {plan["rubric_sha256"], summary.get("rubric_sha256"), analysis.get("rubric_sha256")}
    if len(rubric) != 1:
        raise ExternalImportError("RUBRIC_MISMATCH", "plan, judgments and analysis disagree")
    if analysis.get("stage") != stage:
        raise ExternalImportError("STAGE_MISMATCH", f"analysis is stage {analysis.get('stage')}")
    if summary.get("execution_status") != "MEASURED_JUDGE_CALLS":
        raise ExternalImportError("NOT_MEASURED", "judgments are not measured judge calls")
    if (plan["dataset"], plan["revision"]) != (analysis["dataset"], analysis["revision"]):
        raise ExternalImportError("DATASET_MISMATCH", "plan and analysis name different data")

    split_of = {i: "calibration" for i in plan["calibration"]}
    split_of.update({i: "evaluation" for i in plan["evaluation"]})
    records = run["records"]
    seen: set[int] = set()
    for record in records:
        idx = record["row_idx"]
        if split_of.get(idx) != record.get("split"):
            raise ExternalImportError("SPLIT_MISMATCH", f"row {idx} is not in the plan's split")
        if idx in seen:
            raise ExternalImportError("DUPLICATE_ROW", f"row {idx} appears twice")
        seen.add(idx)

    judge = analysis["judge"]
    for split in ("calibration", "evaluation"):
        rows = [r for r in records if r["split"] == split]
        valid = [r for r in rows if r.get("judge_failure") is not None and not r.get("excluded")]
        pairs = [(bool(r["judge_failure"]), bool(r["true_failure"])) for r in valid]
        claimed = (
            judge["calibration"]["confusion_matrix"]
            if split == "calibration"
            else judge["evaluation"]["judge_confusion_matrix_vs_hidden_labels"]
        )
        if _matrix(pairs) != claimed:
            raise ExternalImportError(
                "RECOUNT_MISMATCH", f"{split} confusion matrix differs from the analysis"
            )
        if split == "evaluation":
            n = len(pairs)
            raw = sum(j for j, _ in pairs) / n if n else None
            truth = sum(t for _, t in pairs) / n if n else None
            if not _close(raw, judge["evaluation"]["raw_judge_failure_rate"]) or not _close(
                truth, judge["evaluation"]["hidden_label_failure_rate"]
            ):
                raise ExternalImportError("RECOUNT_MISMATCH", "evaluation rates differ")
        invalid = len(rows) - len(valid) - sum(bool(r.get("excluded")) for r in rows)
        if invalid != judge["invalid_judge_outputs"][split]:
            raise ExternalImportError("RECOUNT_MISMATCH", f"{split} invalid-output count differs")

    models = list(analysis["usage"]["models_returned"])
    calibration = ExternalJudgeCalibration(
        project_id=project_id,
        provenance=EXTERNAL_PROVENANCE,
        dataset=plan["dataset"],
        dataset_revision=plan["revision"],
        stage=stage,
        judge_model=models[0] if len(models) == 1 else ",".join(sorted(map(str, models))),
        rubric_version=plan["rubric_version"],
        rubric_sha256=plan["rubric_sha256"],
        plan_sha256=_sha256(plan_path),
        analysis_sha256=analysis_sha,
        judgments_sha256=_sha256(judgments_path),
        status=judge["status"],
        summary={
            **analysis,
            "judgment_run": {
                k: summary.get(k)
                for k in ("model", "reasoning_effort", "calls", "spent_usd", "hard_cap_usd")
            },
        },
    )
    session.add(calibration)
    session.flush()
    for record in records:
        session.add(
            ExternalJudgeCase(
                calibration_id=calibration.id,
                row_idx=record["row_idx"],
                instance_id=record["instance_id"],
                split=record["split"],
                benchmark_failure=bool(record["true_failure"]),
                judge_failure=None if record.get("excluded") else record.get("judge_failure"),
                excluded_reason=record.get("excluded")
                or ("INVALID_JUDGE_OUTPUT" if record.get("judge_failure") is None else None),
                judge_reason=_judge_reason(record.get("content")),
                turns_total=record.get("turns_total"),
                truncated=record.get("truncated"),
            )
        )
    session.commit()
    return calibration


def _judge_reason(content: str | None) -> str | None:
    """The judge's own short reason when its output is valid JSON; never invented."""
    if not content:
        return None
    try:
        reason = json.loads(content[content.index("{") : content.rindex("}") + 1]).get("reason")
    except (ValueError, AttributeError):
        return None
    return str(reason)[:400] if reason else None


def main() -> None:
    from argus_api.db import SessionLocal
    from argus_api.seed import DEMO_PROJECT_ID

    parser = argparse.ArgumentParser(description="Import an external judge calibration")
    parser.add_argument("--project", default=DEMO_PROJECT_ID)
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import")
    imp.add_argument("--plan", type=Path, required=True)
    imp.add_argument("--judgments", type=Path, required=True)
    imp.add_argument("--analysis", type=Path, required=True)
    imp.add_argument("--stage", type=int, required=True)
    args = parser.parse_args()
    with SessionLocal() as session:
        record = import_calibration(
            session,
            args.project,
            plan_path=args.plan,
            judgments_path=args.judgments,
            analysis_path=args.analysis,
            stage=args.stage,
        )
        cases = session.scalars(
            select(ExternalJudgeCase).where(ExternalJudgeCase.calibration_id == record.id)
        ).all()
        print(
            json.dumps(
                {
                    "calibration_id": record.id,
                    "provenance": record.provenance,
                    "status": record.status,
                    "cases": len(cases),
                    "analysis_sha256": record.analysis_sha256,
                }
            )
        )


if __name__ == "__main__":
    main()
