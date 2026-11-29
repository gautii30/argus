"""Pre-interview audit: records each scenario's oracle, expected and actual outcome.

Set ARGUS_AUDIT_RESULTS to a new JSON path to save sanitized, machine-readable results; the file
is never overwritten. Scenario rows contain ids, statuses and reason codes only, never secrets.
"""

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import pytest

ROWS: list["Row"] = []


@dataclass
class Row:
    phase: str
    scenario_id: str
    scenario: str
    oracle: str
    expected: Any
    actual: Any
    passed: bool
    evidence: dict[str, Any] = field(default_factory=dict)


class Recorder:
    def __init__(self, phase: str) -> None:
        self.phase = phase

    def check(
        self,
        scenario_id: str,
        scenario: str,
        *,
        oracle: str,
        expected: Any,
        actual: Any,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        passed = expected == actual
        ROWS.append(
            Row(self.phase, scenario_id, scenario, oracle, expected, actual, passed, evidence or {})
        )
        assert passed, f"{scenario_id}: expected {expected!r}, got {actual!r}"


@pytest.fixture
def recorder(request: pytest.FixtureRequest) -> Recorder:
    module = request.module.__name__.rsplit(".", 1)[-1]
    return Recorder(module.removeprefix("test_audit_").upper())


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    target = os.environ.get("ARGUS_AUDIT_RESULTS")
    if not target or not ROWS:
        return
    path = Path(target)
    if path.exists():
        raise RuntimeError(f"refusing to overwrite {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    summary = {
        "rows": len(ROWS),
        "passed": sum(r.passed for r in ROWS),
        "failed": sum(not r.passed for r in ROWS),
    }
    path.write_text(
        json.dumps({"summary": summary, "rows": [asdict(r) for r in ROWS]}, indent=2, default=str)
    )
