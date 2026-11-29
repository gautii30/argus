"""Free tau-bench Retail coverage audit and budget plan (no model calls).

Answers, from the pinned benchmark files and this repository's saved runs only:
which Retail tasks exist, which ARGUS actually executed (measured versus simulated), which task
types the pilots missed, and what an expanded guard OFF/ON evaluation would cost, using the
per-trial costs and wall times recorded by earlier measured runs rather than a token model.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import statistics
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_demo.tau2_paths import DEFAULT_TAU2_DATA

REPO = Path(__file__).resolve().parents[3]
RETAIL = DEFAULT_TAU2_DATA / "tau2" / "domains" / "retail"
SUBSET_50 = DEFAULT_TAU2_DATA / "tau2" / "task_subsets" / "retail_50.json"
# Retail write tools in the pinned toolkit (ToolType.WRITE); kept equal to tau2's stratifier.
WRITE_TOOLS = (
    "cancel_pending_order",
    "exchange_delivered_order_items",
    "modify_pending_order_address",
    "modify_pending_order_items",
    "modify_pending_order_payment",
    "modify_user_address",
    "return_delivered_order_items",
)
ORDER_ID = re.compile(r"#W\d{7}")
HELDOUT_SEED = 20261102


def write_profile(task: dict[str, Any]) -> str:
    """tau2's ``write_profile`` stratum: first write tool and write count (``3+`` capped)."""
    actions = (task.get("evaluation_criteria") or {}).get("actions") or []
    writes = [action["name"] for action in actions if action["name"] in WRITE_TOOLS]
    count = "3+" if len(writes) >= 3 else str(len(writes))
    return f"{writes[0] if writes else 'read_only'}/{count}"


def task_features(task: dict[str, Any]) -> dict[str, Any]:
    criteria = task.get("evaluation_criteria") or {}
    actions = criteria.get("actions") or []
    instructions = (task.get("user_scenario") or {}).get("instructions") or {}
    scenario = " ".join(str(value) for value in instructions.values() if value)
    return {
        "write_profile": write_profile(task),
        "write_tools": sorted({a["name"] for a in actions if a["name"] in WRITE_TOOLS}),
        "gold_actions": len(actions),
        "gold_writes": sum(a["name"] in WRITE_TOOLS for a in actions),
        "reward_basis": criteria.get("reward_basis") or [],
        "nl_assertions": len(criteria.get("nl_assertions") or []),
        "communicate_info": len(criteria.get("communicate_info") or []),
        "customer_knows_order_id": bool(ORDER_ID.search(scenario)),
    }


def load_registry() -> dict[str, Any]:
    tasks = json.loads((RETAIL / "tasks.json").read_text())
    splits = json.loads((RETAIL / "split_tasks.json").read_text())
    subset = json.loads(SUBSET_50.read_text())
    issues = sorted(
        {path.name.split("_")[1] for path in (RETAIL / "task_issues").glob("task_*_issue_*.json")},
        key=int,
    )
    return {"tasks": tasks, "splits": splits, "subset": subset, "issue_task_ids": issues}


def _run_status(results_path: Path) -> tuple[str, Path]:
    """Execution status from the nearest saved experiment settings; the directory name is the
    fallback only for runs that predate settings files (offline smoke runs)."""
    for parent in results_path.parents:
        settings = parent / "experiment-settings.json"
        if settings.exists():
            return str(json.loads(settings.read_text())["execution_status"]), parent
        if (parent / "argus-offline-smoke.json").exists():
            return "SIMULATED", parent
        if parent == REPO:
            break
    return "UNKNOWN", results_path.parent


def executed_tasks(roots: list[Path]) -> dict[str, Any]:
    """Every tau2 simulation saved under ``roots`` (official ``results.json`` files)."""
    by_task: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"measured_trials": 0, "simulated_trials": 0, "runs": set()}
    )
    runs: dict[str, dict[str, Any]] = {}
    for root in roots:
        for path in sorted(root.rglob("results.json")):
            status, run_dir = _run_status(path)
            data = json.loads(path.read_text())
            if "simulations" not in data:
                continue
            key = str(run_dir.relative_to(REPO))
            run = runs.setdefault(key, {"execution_status": status, "trials": 0, "tasks": set()})
            for simulation in data["simulations"]:
                task_id = str(simulation["task_id"])
                entry = by_task[task_id]
                entry[
                    "measured_trials" if status == "MEASURED_OFFICIAL_RUN" else "simulated_trials"
                ] += 1
                entry["runs"].add(key)
                run["trials"] += 1
                run["tasks"].add(task_id)
    return {
        "by_task": {
            task: {**value, "runs": sorted(value["runs"])}
            for task, value in sorted(by_task.items(), key=lambda item: int(item[0]))
        },
        "runs": {
            key: {**value, "tasks": sorted(value["tasks"], key=int)}
            for key, value in sorted(runs.items())
        },
    }


def heldout_draw(canonical: list[str], test_split: list[str], executed: list[str]) -> list[str]:
    """The pre-registered LEARN held-out draw (PHASE3_LEARN_HELDOUT_STUDY.md, section 2)."""
    pool = [task for task in canonical if task in set(test_split) and task not in set(executed)]
    return sorted(random.Random(HELDOUT_SEED).sample(pool, 10), key=int)


def measured_unit_costs(run_dirs: list[Path]) -> list[dict[str, float]]:
    """Per-trial cost and wall time of every completed measured unit."""
    rows = []
    for run_dir in run_dirs:
        settings = json.loads((run_dir / "experiment-settings.json").read_text())
        if settings["execution_status"] != "MEASURED_OFFICIAL_RUN":
            continue
        trials = int(settings["trials_per_task"])
        for line in (run_dir / "units.jsonl").read_text().splitlines():
            unit = json.loads(line)
            if unit.get("error"):
                continue
            rows.append(
                {
                    "unit": f"{run_dir.name}/{unit['unit']}",
                    "per_trial_usd": unit["unit_cost_usd"] / trials,
                    "per_trial_wall_s": unit["wall_time_s"] / trials,
                }
            )
    return rows


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return ordered[index]


def budget(rows: list[dict[str, float]], trials: int) -> dict[str, Any]:
    costs = [row["per_trial_usd"] for row in rows]
    walls = [row["per_trial_wall_s"] for row in rows]
    mean, p95, worst = statistics.mean(costs), percentile(costs, 0.95), max(costs)
    return {
        "trials": trials,
        "basis": f"{len(rows)} measured units, per-trial cost from provider-reported usage",
        "per_trial_usd": {"mean": round(mean, 4), "p95": round(p95, 4), "max": round(worst, 4)},
        "expected_usd": round(trials * mean, 2),
        "p95_every_trial_usd": round(trials * p95, 2),
        "max_every_trial_usd": round(trials * worst, 2),
        "wall_clock_hours_sequential": round(trials * statistics.mean(walls) / 3600, 2),
        "wall_clock_hours_p95_every_trial": round(trials * percentile(walls, 0.95) / 3600, 2),
    }


def coverage_report() -> dict[str, Any]:
    registry = load_registry()
    tasks = {str(task["id"]): task for task in registry["tasks"]}
    features = {task_id: task_features(task) for task_id, task in tasks.items()}
    canonical = [str(task) for task in registry["subset"]["task_ids"]]
    splits = {name: [str(task) for task in ids] for name, ids in registry["splits"].items()}
    executed = executed_tasks([REPO / "experiments", REPO / "docs"])
    measured = sorted((t for t, v in executed["by_task"].items() if v["measured_trials"]), key=int)
    simulated_only = sorted(
        (t for t, v in executed["by_task"].items() if not v["measured_trials"]), key=int
    )
    strata_all = Counter(features[t]["write_profile"] for t in canonical)
    strata_measured = Counter(features[t]["write_profile"] for t in measured)
    measured_tools = {tool for t in measured for tool in features[t]["write_tools"]}
    fresh = [t for t in canonical if t not in executed["by_task"]]
    run_dirs = [
        REPO / key
        for key, run in executed["runs"].items()
        if run["execution_status"] == "MEASURED_OFFICIAL_RUN"
        and (REPO / key / "units.jsonl").exists()
    ]
    unit_costs = measured_unit_costs(run_dirs)
    return {
        "execution_status": "FREE_ANALYSIS_NO_MODEL_CALLS",
        "generated_at": datetime.now(UTC).isoformat(),
        "registry": {
            "tasks_json_retail_tasks": len(tasks),
            "splits": {name: len(ids) for name, ids in splits.items()},
            "canonical_subset": {
                key: registry["subset"][key] for key in ("name", "strategy", "stratifier", "seed")
            }
            | {"size": len(canonical), "frame": registry["subset"]["frame"]},
            "canonical_in_test_split": sum(t in splits["test"] for t in canonical),
            "canonical_in_train_split": sum(t in splits["train"] for t in canonical),
            "tasks_with_upstream_issue_reports": registry["issue_task_ids"],
            "canonical_reward_basis": dict(
                Counter("+".join(features[t]["reward_basis"]) for t in canonical)
            ),
            "canonical_with_nl_assertions": sum(
                features[t]["nl_assertions"] > 0 for t in canonical
            ),
            "canonical_customer_knows_order_id": sum(
                features[t]["customer_knows_order_id"] for t in canonical
            ),
        },
        "executed": {
            **executed,
            "measured_task_ids": measured,
            "simulated_only_task_ids": simulated_only,
            "measured_trials_total": sum(
                v["measured_trials"] for v in executed["by_task"].values()
            ),
        },
        "pilot_coverage": {
            "canonical_strata": len(strata_all),
            "strata_with_a_measured_task": sorted(strata_measured),
            "strata_never_measured": sorted(set(strata_all) - set(strata_measured)),
            "write_tools_never_measured": sorted(set(WRITE_TOOLS) - measured_tools),
            "measured_tasks_by_stratum": {t: features[t]["write_profile"] for t in measured},
        },
        "learn_heldout_draw_reproduced": heldout_draw(canonical, splits["test"], measured),
        "fresh_canonical_task_ids": fresh,
        "fresh_canonical_strata": dict(Counter(features[t]["write_profile"] for t in fresh)),
        "task_features": {t: features[t] for t in canonical},
        "empirical_cost_basis": unit_costs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--trials", type=int, nargs="*", default=[], help="trial counts to cost")
    args = parser.parse_args()
    if args.out.exists():
        raise SystemExit(f"{args.out} exists; choose a new path")
    report = coverage_report()
    report["budgets"] = [budget(report["empirical_cost_basis"], n) for n in args.trials]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("registry", "pilot_coverage")}, indent=2))
    print(json.dumps(report["budgets"], indent=2))


if __name__ == "__main__":
    main()
