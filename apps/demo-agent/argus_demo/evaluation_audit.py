"""Evaluation-validity audit over saved tau2 run directories (no model calls).

For each run: per-arm success with Wilson 95% intervals, the paired OFF/ON comparison (pairs are
(task, trial) with an identical seed in both arms), an exact McNemar test on discordant pairs,
and the reward components behind "success" (database check vs LLM-judged natural-language
assertions). Missing outcomes, duplicate trials and seed mismatches are reported, never
silently counted.

    python -m argus_demo.evaluation_audit <run dir>... --out <new json path>
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

from argus_api.learn import run_artifacts

from argus_demo.tau2_analysis import wilson_interval

ARMS = ("guard_off", "guard_on")


def trial_rows(units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for unit in units:
        for sim in unit.get("simulations") or []:
            info = sim.get("reward_info") or {}
            reward = info.get("reward")
            nl = info.get("nl_assertions")
            rows.append(
                {
                    "condition": unit.get("condition"),
                    "task_id": str(unit.get("task_id")),
                    "trial": sim.get("trial"),
                    "seed": sim.get("seed"),
                    "reward": reward if isinstance(reward, int | float) else None,
                    "db_match": (info.get("db_check") or {}).get("db_match"),
                    # tau2 stores "met" as a string; an empty list means no judge ran.
                    "nl_assertions_judged": len(nl) if isinstance(nl, list) else 0,
                    "nl_assertions_met": None
                    if not isinstance(nl, list) or not nl
                    else all(str(a.get("met")).strip().lower() == "true" for a in nl),
                    "reward_basis": info.get("reward_basis"),
                    "termination_reason": sim.get("termination_reason"),
                    "error": unit.get("error"),
                }
            )
    return rows


def exact_mcnemar(b: int, c: int) -> float | None:
    """Two-sided exact McNemar (binomial on discordant pairs)."""
    n = b + c
    if n == 0:
        return None
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return float(min(1.0, 2 * tail))


def arm_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [r for r in rows if r["reward"] is not None]
    successes = sum(r["reward"] >= 1 for r in scored)
    missing = len(rows) - len(scored)
    return {
        "trials": len(rows),
        "with_outcome": len(scored),
        "missing_outcome": missing,
        "successes": successes,
        "success_rate": successes / len(scored) if scored else None,
        "wilson95": wilson_interval(successes, len(scored)),
        # Sensitivity: a missing outcome counted as a failure (worst case for the arm).
        "success_rate_missing_as_failure": successes / len(rows) if rows else None,
        "db_match": sum(r["db_match"] is True for r in scored),
        "trials_with_llm_judged_assertions": sum(
            bool(r.get("nl_assertions_judged")) for r in scored
        ),
        "llm_judged_trials_all_met": sum(r["nl_assertions_met"] is True for r in scored),
        "reward_disagrees_with_db_check": sum(
            (r["reward"] >= 1) != bool(r["db_match"]) for r in scored if r["db_match"] is not None
        ),
    }


def audit_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    keys = Counter((r["condition"], r["task_id"], r["trial"]) for r in rows)
    duplicates = sorted(str(k) for k, n in keys.items() if n > 1)
    arms = {arm: [r for r in rows if r["condition"] == arm] for arm in ARMS}
    unknown = sorted({str(r["condition"]) for r in rows} - set(ARMS))
    by_key = {arm: {(r["task_id"], r["trial"]): r for r in arms[arm]} for arm in ARMS}
    pairs, seed_mismatch, unpaired = [], [], []
    for key in sorted(set(by_key["guard_off"]) | set(by_key["guard_on"])):
        off, on = by_key["guard_off"].get(key), by_key["guard_on"].get(key)
        if off is None or on is None:
            unpaired.append(str(key))
        elif off["seed"] != on["seed"]:
            seed_mismatch.append(str(key))
        elif off["reward"] is not None and on["reward"] is not None:
            pairs.append((off["reward"] >= 1, on["reward"] >= 1))
    b = sum(off and not on for off, on in pairs)  # OFF succeeded, ON failed
    c = sum(on and not off for off, on in pairs)  # ON succeeded, OFF failed
    return {
        "arms": {arm: arm_summary(arms[arm]) for arm in ARMS},
        "integrity": {
            "duplicate_trials": duplicates,
            "unknown_conditions": unknown,
            "unpaired": unpaired,
            "seed_mismatch": seed_mismatch,
            "valid": not (duplicates or unknown or seed_mismatch),
        },
        "paired": {
            "pairs": len(pairs),
            "both_success": sum(off and on for off, on in pairs),
            "both_fail": sum(not off and not on for off, on in pairs),
            "off_only": b,
            "on_only": c,
            "difference_on_minus_off": (c - b) / len(pairs) if pairs else None,
            "exact_mcnemar_p": exact_mcnemar(b, c),
        },
    }


def audit_run(run_dir: Path) -> dict[str, Any]:
    settings, units, digest = run_artifacts(run_dir)
    result = audit_rows(trial_rows(units))
    return {
        "run": run_dir.name,
        "artifact_sha256": digest,
        "execution_status": settings.get("execution_status"),
        "tau2_version": settings.get("tau2_version"),
        "tau2_commit": settings.get("tau2_commit"),
        "agent_model": settings.get("model"),
        "user_model": settings.get("user_model"),
        "configuration_deviations": settings.get("configuration_deviations"),
        "guard_policy": next((u.get("guard_policy") for u in units if u.get("guard_policy")), None),
        **result,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_dirs", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.exists():
        raise SystemExit(f"refusing to overwrite {args.out}")
    report = {"runs": [audit_run(d) for d in args.run_dirs]}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
