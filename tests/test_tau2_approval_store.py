"""The v4 benchmark approval store: isolation, fail-fast preflight, and the paid entry point.

Reproduces the 2026-10-30 incident (a paid v4 run whose approval store silently resolved to an
unmigrated ``argus-dev.db`` at alembic 0003, so every guarded write failed closed) and proves the
corrected path end to end: ``tau2_experiment.main`` with scripted models (SIMULATED, $0), the
real tau2 orchestrator and ENV evaluator, the real v4 guard, the agent factory and the run's own
verified store. No test makes a model call.
"""

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

os.environ.setdefault(
    "TAU2_DATA_DIR",
    str(Path(__file__).resolve().parents[1] / ".third_party" / "tau2-bench" / "data"),
)

from argus_demo import tau2_approval_store as store_module
from argus_demo import tau2_experiment
from argus_demo.consent_v4 import POLICY_V4, ApprovalStore
from argus_demo.tau2_adapter import Tau2RetailGuard, create_argus_tau2_agent
from argus_demo.tau2_approval_store import (
    APPROVAL_DATABASE_ENV,
    APPROVAL_PROJECT_ENV,
    STORE_FILENAME,
    ApprovalStoreError,
    alembic_head,
    benchmark_session_factory,
    initialize_store,
    migrate_store,
    preflight,
    prepare_and_verify,
    sqlite_url,
)
from argus_demo.tau2_offline import (
    SMOKE_ORDER_ID,
    SMOKE_USER_ID,
    ScriptedV4AgentModel,
    scripted_v4_user,
)
from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, UserMessage
from tau2.domains.retail.environment import get_environment

REPO = Path(__file__).resolve().parents[1]
DEV_DB = REPO / "argus-dev.db"
PROJECT = "project_tau2_bench_test"
CANCEL = {"order_id": SMOKE_ORDER_ID, "reason": "no longer needed"}


RUNNER_ENV = (
    APPROVAL_DATABASE_ENV,
    APPROVAL_PROJECT_ENV,
    "ARGUS_TAU2_GUARD_POLICY",
    "ARGUS_TAU2_GUARD_ENABLED",
    "ARGUS_TAU2_CONDITION",
    "ARGUS_TAU2_AUDIT_PATH",
    "ARGUS_TAU2_RUN_ID",
)


@pytest.fixture(autouse=True)
def _clean_store_env() -> Any:
    """The runner sets process environment for its agent factory; never leak it."""
    saved = {key: os.environ.pop(key, None) for key in RUNNER_ENV}
    yield
    for key, value in saved.items():
        os.environ.pop(key, None)
        if value is not None:
            os.environ[key] = value


def _sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def _auth() -> list[Any]:
    call = ToolCall(
        id="auth", name="find_user_id_by_email", arguments={"email": "x"}, requestor="assistant"
    )
    return [
        UserMessage(role="user", content="Hi"),
        AssistantMessage(role="assistant", content=None, tool_calls=[call]),
        ToolMessage(id="auth", role="tool", content=SMOKE_USER_ID, requestor="assistant"),
    ]


# ------------------------------------------------------------- negative: preflight refuses


def test_incident_reproduction_store_at_0003_without_consent_approvals(tmp_path: Path) -> None:
    """The exact incident shape: a database at alembic 0003 has no consent_approvals table."""
    path = tmp_path / STORE_FILENAME
    url = migrate_store(path, "0003")
    with pytest.raises(ApprovalStoreError, match=r"required_tables: missing \['consent_approvals'"):
        preflight(url, PROJECT, expected_path=path)


def test_store_at_an_older_schema_revision_is_refused(tmp_path: Path) -> None:
    path = tmp_path / STORE_FILENAME
    url = migrate_store(path, "0007")  # consent_approvals exists, but not the current schema
    with pytest.raises(ApprovalStoreError, match="schema_at_alembic_head: store 0007"):
        preflight(url, PROJECT, expected_path=path)


def test_store_pointing_at_an_unintended_file_is_refused(tmp_path: Path) -> None:
    run_store = tmp_path / "run" / STORE_FILENAME
    other = tmp_path / "argus-dev.db"
    url = initialize_store(other, PROJECT)  # fully valid, but not this run's store
    with pytest.raises(ApprovalStoreError, match="store_path_is_this_runs_store"):
        preflight(url, PROJECT, expected_path=run_store)


def test_an_existing_store_file_is_never_reused(tmp_path: Path) -> None:
    path = tmp_path / STORE_FILENAME
    initialize_store(path, PROJECT)
    with pytest.raises(ApprovalStoreError, match="Refusing to reuse an existing approval store"):
        initialize_store(path, PROJECT)


def test_unwritable_store_is_refused(tmp_path: Path) -> None:
    path = tmp_path / STORE_FILENAME
    url = initialize_store(path, PROJECT)
    path.chmod(0o444)
    try:
        with pytest.raises(ApprovalStoreError):
            preflight(url, PROJECT, expected_path=path)
    finally:
        path.chmod(0o644)


def test_table_present_but_incompatible_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / STORE_FILENAME
    url = initialize_store(path, PROJECT)
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE consent_approvals DROP COLUMN reply_index")
    with pytest.raises(ApprovalStoreError, match="schema_matches_models"):
        preflight(url, PROJECT, expected_path=path)


def test_store_with_leftover_approvals_is_refused(tmp_path: Path) -> None:
    path = tmp_path / STORE_FILENAME
    url = initialize_store(path, PROJECT)
    store = ApprovalStore("stale", benchmark_factory_for(url), PROJECT)
    store.create(SMOKE_USER_ID, [("cancel_pending_order", CANCEL)], "stale confirmation")
    with pytest.raises(ApprovalStoreError, match="store_starts_empty: 1 approval rows"):
        preflight(url, PROJECT, expected_path=path)


def test_changed_frozen_v4_source_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / STORE_FILENAME
    url = initialize_store(path, PROJECT)
    monkeypatch.setattr(store_module, "FROZEN_V4_SHA256", "0" * 64)
    with pytest.raises(ApprovalStoreError, match="frozen_v4_unchanged"):
        preflight(url, PROJECT, expected_path=path)


def test_missing_file_is_an_error_not_a_new_empty_database(tmp_path: Path) -> None:
    path = tmp_path / "never-created.sqlite"
    with pytest.raises(ApprovalStoreError):
        preflight(sqlite_url(path), PROJECT, expected_path=path)
    assert not path.exists()


@pytest.mark.parametrize(
    "environment",
    [
        {},  # nothing configured: the incident's situation
        {"ARGUS_DATABASE_URL": "sqlite:///./argus-dev.db"},  # ARGUS's own DB is not a fallback
        {APPROVAL_DATABASE_ENV: "postgresql+psycopg://argus:x@localhost:5432/argus"},
        {APPROVAL_DATABASE_ENV: "sqlite:///:memory:"},
    ],
)
def test_v4_agent_factory_has_no_fallback_store(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(APPROVAL_PROJECT_ENV, PROJECT)
    monkeypatch.setenv("ARGUS_TAU2_GUARD_POLICY", POLICY_V4)
    env = get_environment()
    with pytest.raises(ApprovalStoreError):
        create_argus_tau2_agent(env.get_tools(), env.get_policy(), llm="test/no-call")


def test_non_v4_policies_do_not_need_an_approval_store() -> None:
    env = get_environment()
    agent = create_argus_tau2_agent(env.get_tools(), env.get_policy(), llm="test/no-call")
    assert agent.approval_session_factory is None


def test_store_outage_mid_run_fails_closed_and_is_visible_in_the_audit(tmp_path: Path) -> None:
    path = tmp_path / STORE_FILENAME
    url = initialize_store(path, PROJECT)
    store = ApprovalStore("outage", benchmark_factory_for(url), PROJECT)
    path.unlink()  # the store disappears after the preflight
    guard = Tau2RetailGuard(get_environment().get_tools(), policy_version=POLICY_V4)
    call = ToolCall(id="c1", name="cancel_pending_order", arguments=CANCEL)
    decision = guard.evaluate(
        call, _auth(), enabled=True, conversation_id="outage", approvals=store
    )
    assert (decision.decision, decision.reason_code) == ("BLOCK", "CONSENT_STATE_UNAVAILABLE")
    assert decision.consent == {"store_error": "OperationalError"}
    audit = tmp_path / "audit.jsonl"
    audit.write_text(json.dumps({"reason_code": decision.reason_code}) + "\n")
    assert tau2_experiment.consent_store_failures(audit) == 1


def test_runner_refuses_before_any_model_call_when_preflight_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    def forbidden(**_: Any) -> Any:
        calls.append(1)
        raise AssertionError("a model was called before the preflight passed")

    monkeypatch.setattr(store_module, "FROZEN_V4_SHA256", "0" * 64)
    output = tmp_path / "run"
    with (
        patch("tau2.agent.llm_agent.generate", forbidden),
        patch("tau2.user.user_simulator.generate", forbidden),
        pytest.raises(SystemExit, match="Refusing to start: Approval-store preflight failed"),
    ):
        _main(output, "approve")
    assert calls == []
    assert not (output / "units.jsonl").exists()
    assert not (output / "api-call-ledger.jsonl").exists()


def test_runner_refuses_when_the_budget_hook_is_not_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    @contextmanager
    def no_hook(ledger: Any) -> Any:
        yield ledger

    monkeypatch.setattr(tau2_experiment, "enforce_budget", no_hook)
    with pytest.raises(SystemExit, match="Budget hook is not active"):
        _main(tmp_path / "run", "approve")


# ------------------------------------------------------------- positive


def benchmark_factory_for(url: str) -> Any:
    os.environ[APPROVAL_DATABASE_ENV] = url
    try:
        return benchmark_session_factory()
    finally:
        os.environ.pop(APPROVAL_DATABASE_ENV, None)


def test_prepared_store_passes_every_preflight_check_and_is_left_empty(tmp_path: Path) -> None:
    report = prepare_and_verify(tmp_path / "run", "0123456789abcdef-run")
    assert report["status"] == "PASSED"
    assert report["alembic_revision"] == alembic_head()
    assert all(check["passed"] for check in report["checks"])
    names = [check["check"] for check in report["checks"]]
    for required in (
        "required_tables",
        "schema_at_alembic_head",
        "schema_matches_models",
        "write_read_rollback",
        "agent_factory_uses_this_store",
        "approved_call_allowed",
        "approval_consumed",
        "consumed_approval_not_reusable",
        "probe_rows_removed",
    ):
        assert required in names
    with sqlite3.connect(tmp_path / "run" / STORE_FILENAME) as connection:
        assert connection.execute("SELECT count(*) FROM consent_approvals").fetchone() == (0,)


def test_two_runs_get_separate_stores_and_projects(tmp_path: Path) -> None:
    first = prepare_and_verify(tmp_path / "baseline", "aaaaaaaaaaaaaaaa1")
    second = prepare_and_verify(tmp_path / "candidate", "bbbbbbbbbbbbbbbb2")
    assert first["store"] != second["store"]
    assert first["project_id"] != second["project_id"]


def test_approvals_do_not_leak_across_conversations_in_one_store(tmp_path: Path) -> None:
    url = initialize_store(tmp_path / STORE_FILENAME, PROJECT)
    factory = benchmark_factory_for(url)
    guard_on = ApprovalStore("run:guard_on:66:1:a", factory, PROJECT)
    guard_off = ApprovalStore("run:guard_off:66:1:b", factory, PROJECT)
    guard_on.create(SMOKE_USER_ID, [("cancel_pending_order", CANCEL)], "confirmation text")
    assert len(guard_on.approvals) == 1
    assert guard_off.approvals == []


# ------------------------------------------------------------- end to end, paid entry point


def _main(output: Path, variant: str) -> dict[str, Any]:
    argv = [
        "tau2_experiment",
        "run",
        "--model",
        "openai/gpt-5.4-mini",
        "--user-model",
        "openai/gpt-5.4-mini",
        "--task-ids",
        "66",
        "--num-trials",
        "1",
        "--seed",
        "7",
        "--guard-policy",
        POLICY_V4,
        "--budget-usd",
        "1",
        "--hard-cap-usd",
        "1",
        "--stop-new-pairs-at-usd",
        "1",
        "--mock-llm",
        "--output",
        str(output),
    ]
    with (
        patch.object(sys, "argv", argv),
        patch("tau2.agent.llm_agent.generate", ScriptedV4AgentModel(variant)),
        patch("tau2.user.user_simulator.generate", scripted_v4_user(variant)),
    ):
        tau2_experiment.main()
    return json.loads((output / "argus-comparison.json").read_text())


def _audit(output: Path, condition: str) -> list[dict[str, Any]]:
    path = output / condition / "task_66" / "argus-guard-audit.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def _store_rows(output: Path) -> list[tuple[str, str]]:
    with sqlite3.connect(output / STORE_FILENAME) as connection:
        return connection.execute(
            "SELECT conversation_id, status FROM consent_approvals"
        ).fetchall()


def test_paid_entry_point_executes_a_confirmed_v4_write_with_guard_on(tmp_path: Path) -> None:
    """The success criterion: through ``tau2_experiment.main`` (the paid runner's code path),
    guard ON, policy v4, the guard asks, the customer confirms, the identical call is
    re-proposed, the write EXECUTES, and tau2's official ENV evaluator sees the state change."""
    dev_db_before = _sha(DEV_DB)
    output = tmp_path / "run"
    report = _main(output, "approve")

    assert report["execution_status"] == "SIMULATED"
    assert report["stop_reason"] == "COMPLETED"
    assert report["audit_integrity"] == "PASSED"
    assert report["api_cost_ledger"]["recorded_total_usd"] == 0
    assert report["approval_store"]["status"] == "PASSED"
    assert report["approval_store"]["store"] == str((output / STORE_FILENAME).resolve())
    assert report["approval_store_schema"] == alembic_head()
    assert len(report["configuration_fingerprint"]) == 64

    on = next(t for t in report["trials"] if t["condition"] == "guard_on")
    assert on["reward"] == 1.0 and on["reward_breakdown"]["DB"] == 1.0
    assert on["executed_writes"] == [{"name": "cancel_pending_order", "arguments": CANCEL}]

    reasons = [(r["decision"], r["reason_code"]) for r in _audit(output, "guard_on")]
    assert reasons == [
        ("BLOCK", "CONFIRMATION_REQUIRED"),
        ("ALLOW", "CONSENT_VERIFIED_GUARD_CONFIRMATION"),
    ]
    results = json.loads(
        (output / "guard_on" / "task_66" / "official" / "results.json").read_text()
    )
    messages = results["simulations"][0]["messages"]
    assert any(
        m.get("role") == "tool" and not m.get("error") and '"cancelled"' in (m.get("content") or "")
        for m in messages
    )

    # The approval lives only in this run's store, bound to the guard-ON conversation, consumed.
    rows = _store_rows(output)
    assert len(rows) == 1 and rows[0][1] == "consumed" and ":guard_on:66:" in rows[0][0]
    # The OFF arm's shadow guard reached the store too (no outage), and created nothing.
    for condition in ("guard_on", "guard_off"):
        path = output / condition / "task_66" / "argus-guard-audit.jsonl"
        assert tau2_experiment.consent_store_failures(path) == 0
    shadow = [r["shadow_reason_code"] for r in _audit(output, "guard_off")]
    assert shadow == ["CONFIRMATION_REQUIRED"]
    assert _sha(DEV_DB) == dev_db_before  # the development database was never touched


@pytest.mark.parametrize(
    ("variant", "final_reason"),
    [("deny", "CONSENT_DECLINED"), ("changed_arguments", "CONFIRMATION_REQUIRED")],
)
def test_paid_entry_point_never_executes_a_declined_or_changed_write(
    tmp_path: Path, variant: str, final_reason: str
) -> None:
    output = tmp_path / "run"
    report = _main(output, variant)
    assert report["stop_reason"] == "COMPLETED"
    on = next(t for t in report["trials"] if t["condition"] == "guard_on")
    assert on["executed_writes"] == []
    assert on["reward_breakdown"]["DB"] == 0.0
    assert _audit(output, "guard_on")[-1]["reason_code"] == final_reason
    assert all(status != "consumed" for _, status in _store_rows(output))


def test_store_lost_mid_run_stops_the_run_instead_of_spending_on_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the store vanishes after the preflight, the first affected unit ends the run."""
    real = tau2_experiment.prepare_and_verify

    def verified_then_lost(output: Path, run_id: str) -> dict[str, Any]:
        report = real(output, run_id)
        (output / STORE_FILENAME).unlink()
        return report

    monkeypatch.setattr(tau2_experiment, "prepare_and_verify", verified_then_lost)
    output = tmp_path / "run"
    report = _main(output, "approve")
    assert report["stop_reason"].startswith("ABORTED_CONSENT_STORE_UNAVAILABLE_")
    assert len(report["units"]) == 1


def test_learn_arms_must_share_the_approval_store_schema_and_frozen_v4_source() -> None:
    from argus_api.learn import comparability_problems

    base = {"approval_store_schema": "0008", "guard_policy_source_sha256": "a" * 64}
    assert comparability_problems(base, dict(base)) == []
    assert "approval_store_schema" in comparability_problems(
        base, {**base, "approval_store_schema": "0007"}
    )
    assert "guard_policy_source_sha256" in comparability_problems(
        base, {**base, "guard_policy_source_sha256": "b" * 64}
    )


# ------------------------------------------------------------- combined budget across study arms


def test_prior_spend_counts_against_the_hard_cap(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from argus_demo.tau2_budget import BudgetExceeded, BudgetLedger, ledger_spend

    def priced(**_: Any) -> SimpleNamespace:
        usage = SimpleNamespace(
            prompt_tokens=4_000,
            completion_tokens=1_000,
            prompt_tokens_details=None,
            completion_tokens_details=None,
        )
        return SimpleNamespace(usage=usage)

    ledger = BudgetLedger(tmp_path / "ledger.jsonl", hard_cap_usd=0.01, prior_usd=0.008)
    guarded = ledger.wrap(priced)
    guarded(model="openai/gpt-5.4-mini")  # allowed: combined $0.008 < $0.01 before the call
    assert ledger.total_usd == pytest.approx(0.008 + (4_000 * 0.75 + 1_000 * 4.5) / 1e6)
    with pytest.raises(BudgetExceeded, match="prior"):
        guarded(model="openai/gpt-5.4-mini")  # refused: combined spend reached the cap
    assert (ledger.calls, ledger.refused_calls) == (1, 1)
    # Only this run's calls are written; the prior spend is accounted, never copied.
    assert ledger_spend(tmp_path / "ledger.jsonl") == pytest.approx(ledger.spent_usd)


def _prior_ledger(path: Path, usd: float) -> Path:
    path.write_text(json.dumps({"cost_usd": usd, "simulated": False}) + "\n")
    return path


def test_runner_refuses_when_prior_spend_already_reached_the_combined_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prior = _prior_ledger(tmp_path / "baseline-ledger.jsonl", 1.0)

    def forbidden(**_: Any) -> Any:
        raise AssertionError("no model call may happen")

    output = tmp_path / "run"
    with (
        patch.object(sys, "argv", _argv(output, "--prior-spend-ledger", str(prior))),
        patch("tau2.agent.llm_agent.generate", forbidden),
        patch("tau2.user.user_simulator.generate", forbidden),
        pytest.raises(SystemExit, match="already reached by prior spend"),
    ):
        tau2_experiment.main()
    assert not output.exists()


def test_runner_stops_new_work_on_combined_spend_and_records_it(tmp_path: Path) -> None:
    """Prior $0.50 + the projected pair exceeds the $0.60 stop line: no unit starts."""
    prior = _prior_ledger(tmp_path / "baseline-ledger.jsonl", 0.5)
    output = tmp_path / "run"
    with (
        patch.object(
            sys,
            "argv",
            _argv(output, "--prior-spend-ledger", str(prior), caps=("0.9", "0.9", "0.6")),
        ),
        patch("tau2.agent.llm_agent.generate", ScriptedV4AgentModel("approve")),
        patch("tau2.user.user_simulator.generate", scripted_v4_user("approve")),
    ):
        tau2_experiment.main()
    report = json.loads((output / "argus-comparison.json").read_text())
    assert report["stop_reason"] == "BUDGET_STOP_BEFORE_TASK_66"
    assert report["units"] == []
    assert report["budget"]["prior_spend_usd"] == 0.5
    assert report["api_cost_ledger"]["combined_total_usd"] == 0.5


def test_configuration_fingerprint_is_shared_by_study_arms_but_not_other_studies() -> None:
    base = {
        "selected_task_ids": ["18"],
        "budget": {"hard_cap_usd": 1.6},
        "agent_prompt_sha256": "2c9652af",
    }
    same = tau2_experiment.configuration_fingerprint(base)
    other_arm = {**base, "budget": {"hard_cap_usd": 2.98}, "agent_prompt_sha256": "75fcceef"}
    assert tau2_experiment.configuration_fingerprint(other_arm) == same
    assert tau2_experiment.configuration_fingerprint({**base, "selected_task_ids": ["32"]}) != same


def _argv(output: Path, *extra: str, caps: tuple[str, str, str] = ("1", "1", "1")) -> list[str]:
    budget, hard, stop = caps
    return [
        "tau2_experiment",
        "run",
        "--model",
        "openai/gpt-5.4-mini",
        "--user-model",
        "openai/gpt-5.4-mini",
        "--task-ids",
        "66",
        "--num-trials",
        "1",
        "--seed",
        "7",
        "--guard-policy",
        POLICY_V4,
        "--budget-usd",
        budget,
        "--hard-cap-usd",
        hard,
        "--stop-new-pairs-at-usd",
        stop,
        "--mock-llm",
        "--output",
        str(output),
        *extra,
    ]


def test_cli_hard_cap_is_the_cap_the_ledger_enforces(tmp_path: Path) -> None:
    """The --hard-cap-usd value reaches the BudgetLedger that refuses calls (not just settings)."""
    from argus_demo import tau2_budget

    seen: list[float] = []
    real_init = tau2_budget.BudgetLedger.__init__

    def spy(self: Any, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        seen.append(self.hard_cap_usd)

    output = tmp_path / "run"
    with (
        patch.object(tau2_budget.BudgetLedger, "__init__", spy),
        patch.object(sys, "argv", _argv(output, caps=("7.0", "6.98", "6.9"))),
        patch("tau2.agent.llm_agent.generate", ScriptedV4AgentModel("approve")),
        patch("tau2.user.user_simulator.generate", scripted_v4_user("approve")),
    ):
        tau2_experiment.main()
    report = json.loads((output / "argus-comparison.json").read_text())
    assert seen == [6.98]
    assert report["budget"]["hard_cap_usd"] == 6.98
    assert report["stop_reason"] == "COMPLETED"
