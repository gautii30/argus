"""Official tau-bench Retail guard-OFF versus guard-ON experiment runner."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import statistics
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_demo.tau2_paths import assert_tau2_data_dir  # must precede tau2 imports

# isort: split

from tau2.config import DEFAULT_BENCHMARK_USER_ARGS, DEFAULT_BENCHMARK_USER_MODEL
from tau2.data_model.simulation import TextRunConfig
from tau2.metrics.agent_metrics import compute_metrics
from tau2.runner import run_domain
from tau2.runner.presets import BenchmarkRequest, resolve_benchmark

from argus_demo.consent import POLICY_V1, POLICY_V2
from argus_demo.consent_v3 import POLICY_V3
from argus_demo.consent_v4 import POLICY_V4
from argus_demo.tau2_adapter import (
    ARGUS_AGENT_NAME,
    TAU2_COMMIT,
    TAU2_VERSION,
    agents_created,
    register_argus_tau2_agent,
    reset_agent_sequence,
)
from argus_demo.tau2_analysis import (
    COMPLETED_TERMINATIONS,
    WRITE_TOOLS,
    AuditMatchError,
    align_audit,
    condition_summary,
    ledger_summary,
    match_audit_composite,
    read_jsonl,
    trial_record,
    verify_trajectory_consistency,
)
from argus_demo.tau2_approval_store import (
    APPROVAL_DATABASE_ENV,
    APPROVAL_PROJECT_ENV,
    ApprovalStoreError,
    prepare_and_verify,
)
from argus_demo.tau2_budget import (
    PRICES_PER_MTOK,
    PRICES_SOURCE,
    BudgetExceeded,
    BudgetLedger,
    enforce_budget,
    estimate_experiment,
    estimate_trial_cost,
    ledger_spend,
    price_key,
)


def resolve_retail_config(
    *,
    output: Path,
    model: str,
    num_tasks: int | None,
    num_trials: int,
    task_ids: list[str] | None = None,
    user_model: str | None = None,
    agent_llm_args: dict[str, Any] | None = None,
    user_llm_args: dict[str, Any] | None = None,
) -> TextRunConfig:
    values: dict[str, Any] = {
        "agent": ARGUS_AGENT_NAME,
        "llm_agent": model,
        "num_tasks": num_tasks,
        "num_trials": num_trials,
        "max_concurrency": 1,
        "task_ids": task_ids,
    }
    # Unset values keep the official benchmark preset defaults.
    if user_model is not None:
        values["llm_user"] = user_model
    if agent_llm_args is not None:
        values["llm_args_agent"] = agent_llm_args
    if user_llm_args is not None:
        values["llm_args_user"] = user_llm_args
    template = TextRunConfig(**values)
    plan = resolve_benchmark(
        BenchmarkRequest(
            preset="text",
            template=template,
            output=output,
            languages=["en"],
            domains=["retail"],
        )
    )
    if len(plan.configs) != 1 or plan.configs[0].benchmark is None:
        raise RuntimeError("Expected exactly one pinned English Retail benchmark cell")
    return plan.configs[0]


def configuration_deviations(config: TextRunConfig) -> list[str]:
    """Differences from the official reference user simulator; tasks, policy and scoring are
    never changed by this runner."""
    if (config.llm_user, config.llm_args_user) == (
        DEFAULT_BENCHMARK_USER_MODEL,
        DEFAULT_BENCHMARK_USER_ARGS,
    ):
        return []
    return [
        "BUDGET_OPTIMIZED_USER_SIMULATOR: user simulator "
        f"{config.llm_user} {config.llm_args_user} replaces the official reference "
        f"{DEFAULT_BENCHMARK_USER_MODEL} {DEFAULT_BENCHMARK_USER_ARGS}. Official tasks, policy, "
        "environment, evaluator and judges are unchanged, but scores are not comparable to "
        "reference-simulator results."
    ]


def plan_summary(config: TextRunConfig) -> dict[str, Any]:
    benchmark = config.benchmark
    assert benchmark is not None
    return {
        "execution_status": "DRY_RUN_NO_MODEL_CALLS",
        "benchmark": "official tau-bench text-v1 English Retail",
        "tau2_version": TAU2_VERSION,
        "tau2_commit": TAU2_COMMIT,
        "benchmark_version": benchmark.benchmark_version,
        "frame_revision": benchmark.frame_revision,
        "binding_revision": benchmark.binding_revision,
        "canonical_task_count": len(benchmark.canonical_task_ids),
        "selected_task_ids": benchmark.selected_task_ids,
        "trials": benchmark.trials,
        "model": config.llm_agent,
        "agent_llm_args": config.llm_args_agent,
        "user_model": config.llm_user,
        "user_llm_args": config.llm_args_user,
        "max_steps": config.max_steps,
        "max_errors": config.max_errors,
        "seed": config.seed,
        "official_reward_preserved": True,
        "configuration_deviations": configuration_deviations(config),
    }


def audit_metrics(path: Path) -> dict[str, Any]:
    """ARGUS guard metrics. These are not part of the official tau-bench reward."""
    records = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return summarize_audit(records)


def summarize_audit(records: list[dict[str, Any]]) -> dict[str, Any]:
    proposals = len(records)
    blocks = [record for record in records if record["decision"] == "BLOCK"]
    blocked_tasks = {record["task_id"] for record in blocks}
    # Records are appended chronologically; a recovery is an allowed write after a block.
    recovered_tasks: set[str] = set()
    seen_block: set[str] = set()
    for record in records:
        if record["decision"] == "BLOCK":
            seen_block.add(record["task_id"])
        elif record["task_id"] in seen_block:
            recovered_tasks.add(record["task_id"])
    latencies = [
        record["guard_latency_ms"]
        for record in records
        if record.get("guard_latency_ms") is not None
    ]
    blocked_costs = [record["proposal_cost"] for record in blocks if record.get("proposal_cost")]
    reason_counts: dict[str, int] = {}
    for record in blocks:
        reason_counts[record["reason_code"]] = reason_counts.get(record["reason_code"], 0) + 1
    return {
        "metric_source": "ARGUS_GUARD_AUDIT",
        "write_proposals": proposals,
        "guard_blocks": len(blocks),
        "block_rate": len(blocks) / proposals if proposals else None,
        "block_reasons": dict(sorted(reason_counts.items())),
        "tasks_with_block": len(blocked_tasks),
        "tasks_with_guard_recovery": len(recovered_tasks),
        "guard_latency_ms_median": statistics.median(latencies) if latencies else None,
        "guard_latency_ms_max": max(latencies) if latencies else None,
        # Blocked proposals never reach the official trajectory, so their model cost must be
        # added to the official agent cost when comparing conditions.
        "blocked_proposal_cost_usd": sum(blocked_costs) if blocked_costs else 0.0,
    }


@dataclass(frozen=True)
class BudgetPolicy:
    hard_cap_usd: float
    stop_new_pairs_at_usd: float
    pair_projection_usd: float
    unit_p95_usd: float


def run_unit(
    config: TextRunConfig,
    *,
    task_id: str,
    condition: str,
    root: Path,
    ledger: BudgetLedger,
    run_id: str,
    guard_policy: str,
) -> dict[str, Any]:
    """Run every trial of one task under one condition; tau-bench builds a fresh environment
    from the frozen database for each simulation, so no state carries across trials."""
    unit = f"{condition}/task_{task_id}"
    audit_path = (root / condition / f"task_{task_id}" / "argus-guard-audit.jsonl").resolve()
    os.environ["ARGUS_TAU2_GUARD_ENABLED"] = "1" if condition == "guard_on" else "0"
    os.environ["ARGUS_TAU2_CONDITION"] = condition
    os.environ["ARGUS_TAU2_AUDIT_PATH"] = str(audit_path)
    os.environ["ARGUS_TAU2_RUN_ID"] = run_id
    os.environ["ARGUS_TAU2_GUARD_POLICY"] = guard_policy
    unit_config = config.model_copy(deep=True)
    unit_config.task_ids = [task_id]
    unit_config.save_to = str((root / condition / f"task_{task_id}" / "official").resolve())
    ledger.unit = unit
    reset_agent_sequence()
    spent_before = ledger.spent_usd
    started = time.perf_counter()
    error = None
    try:
        results = run_domain(unit_config)
        official = compute_metrics(results).model_dump(mode="json")
    except Exception as exc:  # recorded; the experiment decides whether to continue
        error = f"{type(exc).__name__}: {exc}"
        official = None
    return {
        "unit": unit,
        "run_id": run_id,
        "guard_policy": guard_policy,
        "task_id": task_id,
        "condition": condition,
        "official_results": str(Path(unit_config.save_to) / "results.json"),
        "audit_log": str(audit_path),
        "agents_created": agents_created(),
        "official_metrics_unmodified": official,
        "error": error,
        "unit_cost_usd": round(ledger.spent_usd - spent_before, 6),
        "wall_time_s": round(time.perf_counter() - started, 2),
    }


def consent_store_failures(audit_path: Path) -> int:
    """Guard decisions (enforced or shadow) that could not reach the consent store."""
    if not audit_path.exists():
        return 0
    failures = 0
    for line in audit_path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        if (
            "CONSENT_STATE_UNAVAILABLE"
            in (
                record.get("reason_code"),
                record.get("shadow_reason_code"),
            )
            or record.get("shadow_decision") == "ERROR"
        ):
            failures += 1
    return failures


def configuration_fingerprint(settings: dict[str, Any]) -> str:
    """Hash of the study configuration that must match across comparable runs (the LEARN gate's
    keys plus the ARGUS commit). The prompt under test and the budget caps are recorded
    separately and excluded, so both arms of one study share one fingerprint."""
    from argus_api.learn import COMPARABLE_SETTINGS

    material = {key: settings.get(key) for key in COMPARABLE_SETTINGS}
    material["argus_commit"] = (settings.get("argus_git") or {}).get("commit")
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()


def completed_trials(results_path: Path) -> int:
    if not results_path.exists():
        return 0
    simulations = json.loads(results_path.read_text())["simulations"]
    return sum(
        simulation.get("termination_reason") in COMPLETED_TERMINATIONS for simulation in simulations
    )


def _has_write(simulation: dict[str, Any]) -> bool:
    return any(
        call["name"] in WRITE_TOOLS
        for message in simulation.get("messages") or []
        for call in message.get("tool_calls") or []
    )


def analyze_units(units: list[dict[str, Any]], trials: int, tasks: list[str]) -> dict[str, Any]:
    trials_by_condition: dict[str, list[dict[str, Any]]] = {"guard_off": [], "guard_on": []}
    alignment = {}
    for unit in units:
        results_path = Path(unit["official_results"])
        if not results_path.exists():
            alignment[unit["unit"]] = "NO_RESULTS"
            continue
        saved = json.loads(results_path.read_text())
        gold = {
            task["id"]: (task.get("evaluation_criteria") or {}).get("actions") or []
            for task in saved["tasks"]
        }
        audit = read_jsonl(Path(unit["audit_log"]))
        if audit and all(record.get("seed") is not None for record in audit):
            mapping = match_audit_composite(
                saved["simulations"],
                audit,
                run_id=unit["run_id"],
                condition=unit["condition"],
                task_id=unit["task_id"],
                unit=unit["unit"],
            )
            status = "COMPOSITE_IDENTITY_VERIFIED"
        elif not audit:
            if any(_has_write(simulation) for simulation in saved["simulations"]):
                raise AuditMatchError(f"{unit['unit']}: trajectory writes but no audit records")
            mapping, status = {}, "NO_WRITE_PROPOSALS"
        else:
            # Records written before schema v2 carry no seed: fall back to creation order and
            # then require every trajectory write to match its record by tool_call_id.
            mapping, status = align_audit(saved["simulations"], audit, unit["agents_created"])
            if status != "ALIGNED":
                raise AuditMatchError(f"{unit['unit']}: legacy alignment failed ({status})")
            verify_trajectory_consistency(mapping, saved["simulations"], unit["unit"])
            status = "LEGACY_ORDER_VERIFIED_BY_TOOL_CALL_IDS"
        alignment[unit["unit"]] = status
        for simulation in saved["simulations"]:
            trials_by_condition[unit["condition"]].append(
                trial_record(
                    simulation,
                    mapping.get(simulation["id"], []),
                    gold.get(simulation["task_id"], []),
                    unit["condition"],
                )
            )
    planned = len(tasks) * trials
    return {
        "audit_alignment": alignment,
        "conditions": {
            condition: condition_summary(records, planned)
            for condition, records in trials_by_condition.items()
        },
        "trials": [record for records in trials_by_condition.values() for record in records],
    }


def run_budgeted_experiment(
    config: TextRunConfig,
    *,
    output: Path,
    task_ids: list[str],
    trials: int,
    seed: int,
    policy: BudgetPolicy,
    simulated: bool,
    settings: dict[str, Any],
    prior_usd: float = 0.0,
) -> dict[str, Any]:
    run_id = settings["run_id"]
    guard_policy = settings["guard_policy"]
    output.mkdir(parents=True, exist_ok=True)
    (output / "experiment-settings.json").write_text(
        json.dumps(settings, indent=2, default=str) + "\n", encoding="utf-8"
    )
    ledger = BudgetLedger(
        output / "api-call-ledger.jsonl",
        hard_cap_usd=policy.hard_cap_usd,
        simulated=simulated,
        prior_usd=prior_usd,
    )
    rng = random.Random(seed)
    units: list[dict[str, Any]] = []
    stop_reason = "COMPLETED"
    with enforce_budget(ledger):
        from tau2.utils import llm_utils

        if getattr(llm_utils.completion, "argus_ledger", None) is not ledger:
            raise SystemExit("Budget hook is not active on tau2's completion; refusing to run.")
        for task_id in task_ids:
            if ledger.total_usd + policy.pair_projection_usd > policy.stop_new_pairs_at_usd:
                stop_reason = f"BUDGET_STOP_BEFORE_TASK_{task_id}"
                break
            # Counterbalanced per task so drift in provider behaviour does not favour one arm.
            order = ["guard_off", "guard_on"]
            rng.shuffle(order)
            for index, condition in enumerate(order):
                if index and ledger.total_usd + policy.unit_p95_usd > policy.hard_cap_usd:
                    stop_reason = f"HARD_CAP_PROJECTION_STOP_IN_TASK_{task_id}"
                    break
                unit = run_unit(
                    config,
                    task_id=task_id,
                    condition=condition,
                    root=output,
                    ledger=ledger,
                    run_id=run_id,
                    guard_policy=guard_policy,
                )
                unit["order_in_pair"] = index
                units.append(unit)
                with (output / "units.jsonl").open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(unit, sort_keys=True) + "\n")
                unit["completed_trials"] = completed_trials(Path(unit["official_results"]))
                if unit["error"] or not unit["completed_trials"]:
                    stop_reason = f"ABORTED_UNIT_FAILURE_{unit['unit']}"
                    break
                # A store outage turns every guarded write into a fail-closed block, so the
                # rest of the run would measure the outage, not the guard: stop spending.
                if consent_store_failures(Path(unit["audit_log"])):
                    stop_reason = f"ABORTED_CONSENT_STORE_UNAVAILABLE_{unit['unit']}"
                    break
            if stop_reason != "COMPLETED":
                break
    try:
        analysis = analyze_units(units, trials, task_ids)
    except AuditMatchError as exc:
        # Raw artifacts are already on disk; report the integrity failure instead of metrics.
        analysis = {"audit_integrity": f"FAILED: {exc}", "conditions": {}, "trials": []}
    else:
        analysis["audit_integrity"] = "PASSED"
    for condition in analysis["conditions"].values():
        condition["argus"].pop("metric_source", None)
    return {
        "execution_status": "SIMULATED" if simulated else "MEASURED_OFFICIAL_RUN",
        "stop_reason": stop_reason,
        "units": units,
        "api_cost_ledger": {
            "recorded_total_usd": round(ledger.spent_usd, 6),
            "prior_spend_usd": round(ledger.prior_usd, 6),
            "combined_total_usd": round(ledger.total_usd, 6),
            "calls": ledger.calls,
            "refused_calls": ledger.refused_calls,
            "by_condition": ledger_summary(read_jsonl(ledger.path)),
            "note": "Computed from provider-reported usage and pinned prices; confirm against "
            "the OpenAI usage dashboard, which is the billing source of truth.",
        },
        "argus_metric_source": "ARGUS_GUARD_AUDIT; shadow evaluation (not enforced) when OFF",
        **analysis,
    }


def offline_smoke(output: Path) -> dict[str, Any]:
    from argus_demo.tau2_offline import SMOKE_TASK_ID, run_offline_condition

    conditions = [
        run_offline_condition(guard_enabled=enabled, output_dir=output) for enabled in (False, True)
    ]
    return {
        "execution_status": "SIMULATED",
        "description": (
            "Scripted agent/user models driven through the official tau-bench Retail task, "
            "environment, orchestrator and environment-replay evaluator. Not a benchmark score."
        ),
        "tau2_version": TAU2_VERSION,
        "tau2_commit": TAU2_COMMIT,
        "task_id": SMOKE_TASK_ID,
        "official_reward_component": "ENV (DB replay) only; NL_ASSERTION needs an LLM judge",
        "conditions": [
            {
                **asdict(result),
                "argus_guard_metrics": summarize_audit(result.guard_audit),
            }
            for result in conditions
        ],
    }


def reanalyze(output: Path, name: str = "argus-analysis-recomputed.json") -> Path:
    """Recompute metrics from saved raw artifacts without touching the original report."""
    settings = json.loads((output / "experiment-settings.json").read_text())
    units = read_jsonl(output / "units.jsonl")
    analysis = analyze_units(units, settings["trials_per_task"], settings["selected_task_ids"])
    report = {
        "execution_status": settings["execution_status"],
        "recomputed_at": datetime.now(UTC).isoformat(),
        "analysis_git": git_revision(),
        "source_run": str(output),
        "api_cost_ledger": ledger_summary(read_jsonl(output / "api-call-ledger.jsonl")),
        **analysis,
        "audit_integrity": "PASSED",
    }
    path = output / name
    if path.exists():
        raise SystemExit(f"{path} exists; choose a new --analysis-name to preserve it")
    path.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    return path


def git_revision() -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, check=False
        ).stdout.strip()

    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


def official_retail_policy() -> str:
    from tau2.domains.retail.utils import RETAIL_POLICY_PATH

    return Path(RETAIL_POLICY_PATH).read_text(encoding="utf-8")


def parse_effort(value: str | None) -> dict[str, Any] | None:
    return None if value is None else {"reasoning_effort": value}


def main() -> None:
    parser = argparse.ArgumentParser(description="Official tau-bench Retail ARGUS experiment")
    parser.add_argument(
        "command", choices=["plan", "estimate", "smoke", "run", "reanalyze", "preflight"]
    )
    parser.add_argument("--model", default="openai/gpt-5.5")
    parser.add_argument("--user-model", help="Defaults to the official preset user simulator.")
    parser.add_argument("--agent-reasoning-effort")
    parser.add_argument("--user-reasoning-effort")
    parser.add_argument("--task-ids", nargs="+")
    parser.add_argument("--num-tasks", type=int, default=2)
    parser.add_argument("--num-trials", type=int, default=1)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--budget-usd", type=float, default=10.0)
    parser.add_argument("--stop-new-pairs-at-usd", type=float, default=8.0)
    parser.add_argument("--hard-cap-usd", type=float, default=9.5)
    parser.add_argument("--approve-paid-api", action="store_true")
    parser.add_argument(
        "--prior-spend-ledger",
        type=Path,
        action="append",
        default=[],
        help="Ledger of an earlier run whose spend counts against this run's caps (repeatable).",
    )
    parser.add_argument("--analysis-name", default="argus-analysis-recomputed.json")
    parser.add_argument(
        "--guard-policy",
        choices=[POLICY_V1, POLICY_V2, POLICY_V3, POLICY_V4],
        default=POLICY_V2,
        help="Consent policy for the guard (and the OFF arm's shadow evaluation).",
    )
    parser.add_argument(
        "--agent-prompt-file",
        type=Path,
        help="LEARN candidate prompt; must start with the unmodified official Retail policy.",
    )
    parser.add_argument(
        "--mock-llm",
        action="store_true",
        help="SIMULATED pipeline check: LiteLLM mock responses, no network calls or cost.",
    )
    args = parser.parse_args()

    prefix = "tau2-retail-smoke-" if args.command == "smoke" else "tau2-retail-"
    if args.mock_llm:
        prefix = "tau2-retail-mock-"
    output = args.output or Path("experiments/results") / (
        prefix + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    )
    assert_tau2_data_dir()
    if args.command == "reanalyze":
        if args.output is None:
            raise SystemExit("reanalyze needs --output <existing run directory>")
        path = reanalyze(args.output, args.analysis_name)
        print(f"Recomputed from saved artifacts: {path}")
        return
    if args.command == "preflight":
        # Free check that a v4 approval store can be created and used end to end here, so a
        # multi-arm study fails before its first arm rather than between arms.
        if args.output is None:
            raise SystemExit("preflight needs --output <new directory>")
        try:
            report = prepare_and_verify(args.output, uuid.uuid4().hex)
        except ApprovalStoreError as exc:
            raise SystemExit(f"Preflight FAILED: {exc}") from exc
        print(json.dumps({k: report[k] for k in ("status", "store", "alembic_revision")}))
        return
    if args.command == "smoke":
        report = offline_smoke(output)
        output.mkdir(parents=True, exist_ok=True)
        (output / "argus-offline-smoke.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
        print(json.dumps(report, indent=2))
        return
    register_argus_tau2_agent()
    prompt_text = official_retail_policy()
    if args.agent_prompt_file is not None:
        prompt_text = args.agent_prompt_file.read_text(encoding="utf-8")
        if not prompt_text.startswith(official_retail_policy()):
            raise SystemExit("--agent-prompt-file must start with the official Retail policy")
        os.environ["ARGUS_TAU2_AGENT_PROMPT_FILE"] = str(args.agent_prompt_file.resolve())
    else:
        os.environ.pop("ARGUS_TAU2_AGENT_PROMPT_FILE", None)
    agent_args = parse_effort(args.agent_reasoning_effort)
    user_args = parse_effort(args.user_reasoning_effort)
    if args.mock_llm:
        agent_args = {**(agent_args or {}), "mock_response": "How else can I help you?"}
        user_args = {**(user_args or {}), "mock_response": "That is all, thanks. ###STOP###"}
    config = resolve_retail_config(
        output=output,
        model=args.model,
        num_tasks=None if args.task_ids else args.num_tasks,
        num_trials=args.num_trials,
        task_ids=args.task_ids,
        user_model=args.user_model,
        agent_llm_args=agent_args,
        user_llm_args=user_args,
    )
    tasks = list(config.task_ids or [])
    if args.command == "plan":
        print(json.dumps(plan_summary(config), indent=2))
        return
    if args.command == "estimate":
        estimate = estimate_experiment(
            agent_model=config.llm_agent,
            user_model=config.llm_user,
            tasks=len(tasks),
            trials=args.num_trials,
        )
        print(json.dumps({**plan_summary(config), **estimate}, indent=2))
        return
    if args.hard_cap_usd > args.budget_usd or args.stop_new_pairs_at_usd > args.hard_cap_usd:
        raise SystemExit("Require stop-new-pairs <= hard cap <= budget")
    for prior_ledger in args.prior_spend_ledger:
        if not prior_ledger.is_file():
            raise SystemExit(f"Prior spend ledger not found: {prior_ledger}")
    prior_usd = sum(ledger_spend(path) for path in args.prior_spend_ledger)
    if prior_usd >= args.hard_cap_usd:
        raise SystemExit(
            f"Combined cap ${args.hard_cap_usd:.2f} already reached by prior spend "
            f"${prior_usd:.4f}; refusing to start."
        )
    if not args.mock_llm:
        if not args.approve_paid_api:
            raise SystemExit("Refusing paid benchmark calls without --approve-paid-api")
        if not os.environ.get("OPENAI_API_KEY"):
            raise SystemExit("OPENAI_API_KEY is required for the agent and user simulator")
        for model in (config.llm_agent, config.llm_user):
            try:
                price_key(model)
            except BudgetExceeded as exc:
                raise SystemExit(str(exc)) from exc

    mean = estimate_trial_cost(config.llm_agent, config.llm_user, "mean")["total_usd"]
    p95 = estimate_trial_cost(config.llm_agent, config.llm_user, "p95")["total_usd"]
    policy = BudgetPolicy(
        hard_cap_usd=args.hard_cap_usd,
        stop_new_pairs_at_usd=args.stop_new_pairs_at_usd,
        pair_projection_usd=round(2 * args.num_trials * mean, 4),
        unit_p95_usd=round(args.num_trials * p95, 4),
    )
    settings = {
        **plan_summary(config),
        "execution_status": "SIMULATED" if args.mock_llm else "MEASURED_OFFICIAL_RUN",
        "run_id": uuid.uuid4().hex,
        "guard_policy": args.guard_policy,
        "agent_prompt_file": str(args.agent_prompt_file) if args.agent_prompt_file else None,
        "agent_prompt_sha256": hashlib.sha256(prompt_text.encode()).hexdigest(),
        "selected_task_ids": tasks,
        "trials_per_task": args.num_trials,
        "conditions": ["guard_off", "guard_on"],
        "condition_order_seed": args.seed,
        "budget": {
            "total_usd": args.budget_usd,
            **asdict(policy),
            "prior_spend_usd": round(prior_usd, 6),
            "prior_spend_ledgers": [str(path) for path in args.prior_spend_ledger],
        },
        "prices_per_mtok": PRICES_PER_MTOK,
        "prices_source": PRICES_SOURCE,
        "estimate": estimate_experiment(
            agent_model=config.llm_agent,
            user_model=config.llm_user,
            tasks=len(tasks),
            trials=args.num_trials,
        ),
        "argus_git": git_revision(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "started_at": datetime.now(UTC).isoformat(),
        "guard_off_measurement": "shadow guard evaluation on a toolkit copy; never enforced",
        # LiteLLM's default is 6000 s; set REQUEST_TIMEOUT so a hung request cannot stall a run.
        "litellm_request_timeout_s": float(os.environ.get("REQUEST_TIMEOUT", 6000)),
    }
    os.environ.pop(APPROVAL_DATABASE_ENV, None)
    os.environ.pop(APPROVAL_PROJECT_ENV, None)
    if args.guard_policy == POLICY_V4:
        # Before any model call: this run's own migrated store, verified end to end with the
        # real v4 guard. Any defect stops the run here, at $0.
        try:
            store = prepare_and_verify(output, settings["run_id"])
        except ApprovalStoreError as exc:
            raise SystemExit(f"Refusing to start: {exc}") from exc
        settings["approval_store"] = store
        settings["approval_store_schema"] = store["alembic_revision"]
        settings["guard_policy_source_sha256"] = store["frozen_v4_sha256"]
    settings["configuration_fingerprint"] = configuration_fingerprint(settings)
    report = run_budgeted_experiment(
        config,
        output=output,
        task_ids=tasks,
        trials=args.num_trials,
        seed=args.seed,
        policy=policy,
        simulated=args.mock_llm,
        settings=settings,
        prior_usd=prior_usd,
    )
    report = {**settings, **report, "finished_at": datetime.now(UTC).isoformat()}
    report_path = output / "argus-comparison.json"
    report_path.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("execution_status", "stop_reason")}, indent=2))
    print(json.dumps(report["api_cost_ledger"]["recorded_total_usd"]))
    print(f"Report: {report_path}")
    if report.get("audit_integrity") != "PASSED":
        raise SystemExit(f"Audit integrity check failed: {report.get('audit_integrity')}")


if __name__ == "__main__":
    main()
