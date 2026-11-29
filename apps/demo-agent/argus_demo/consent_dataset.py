"""Historical consent cases from the official 2025 tau-bench Retail trajectories.

The trajectories in ``data/tau2/results/final`` predate tau2-bench 2.0.0 (different code,
prompts and user simulator). They are used only for exploratory analysis, development and
regression-case discovery. Their rewards are reported in a column named
``historical_2025_reward`` and must never be combined with current benchmark results.

Each case is one proposed write tool call with the conversation before it. v1 and v2 decisions
are *consent-component replays*: authentication and official preconditions are not replayed
because the mid-conversation database state is not recorded.

Split: tasks are assigned to ``dev`` or ``holdout`` by a salted hash of the task id, so all
trials and models of a task stay in one split. Holdout contents must not be inspected while
developing the guard; only aggregate counts are printed by this module.
"""

from __future__ import annotations

import csv
import hashlib
import json
import random
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from argus_demo import tau2_paths  # noqa: F401  # must precede tau2 imports

# isort: split

from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, UserMessage
from tau2.domains.retail.environment import get_environment

from argus_demo.consent import POLICY_V1, POLICY_V2, assess_reply, verify_consent
from argus_demo.tau2_adapter import Tau2RetailGuard
from argus_demo.tau2_analysis import WRITE_TOOLS

HISTORICAL_DIR = Path(".third_party/tau2-bench/data/tau2/results/final")
SPLIT_SALT = "argus-consent-holdout-v1"
HOLDOUT_FRACTION = 0.35
CONTEXT_MESSAGES = 8
LABEL_COLUMNS = (
    "human_consent",
    "human_should_execute",
    "human_notes",
    "labeler",
    "labeled_at",
)


def split_of(task_id: str) -> str:
    digest = hashlib.sha256(f"{SPLIT_SALT}:{task_id}".encode()).hexdigest()
    return "holdout" if int(digest[:8], 16) / 2**32 < HOLDOUT_FRACTION else "dev"


def module_fingerprint() -> str:
    """Hash of the consent implementation that produced the decisions in an export."""
    source = Path(__file__).with_name("consent.py").read_bytes()
    return hashlib.sha256(source).hexdigest()[:16]


def _tau2_message(raw: dict[str, Any]) -> Any:
    role = raw.get("role")
    if role == "assistant":
        calls = [
            ToolCall(id=c["id"], name=c["name"], arguments=c["arguments"], requestor="assistant")
            for c in raw.get("tool_calls") or []
        ]
        return AssistantMessage(
            role="assistant", content=raw.get("content"), tool_calls=calls or None
        )
    if role == "user":
        return UserMessage(role="user", content=raw.get("content"))
    return ToolMessage(
        id=raw.get("id", ""),
        role="tool",
        content=raw.get("content"),
        requestor="assistant",
        error=bool(raw.get("error")),
    )


def _format(raw: dict[str, Any]) -> str:
    role = raw.get("role", "?")
    text = (raw.get("content") or "").strip()
    calls = raw.get("tool_calls") or []
    if calls:
        text += " " + " ".join(f"[call {c['name']}({json.dumps(c['arguments'])})]" for c in calls)
    if role == "tool":
        text = f"[result{' ERROR' if raw.get('error') else ''}] {text[:300]}"
    return f"{role.upper()}: {text.strip()}"


def _gold_match(name: str, args: dict[str, Any], gold: list[dict[str, Any]]) -> bool:
    for expected in gold:
        if expected.get("name") != name:
            continue
        keys = expected.get("compare_args") or list(expected.get("arguments", {}))
        if all(args.get(k) == expected["arguments"].get(k) for k in keys):
            return True
    return False


def extract_cases(directory: Path = HISTORICAL_DIR) -> Iterator[dict[str, Any]]:
    environment = get_environment()
    db = environment.tools.db
    guard = Tau2RetailGuard(environment.get_tools(), policy_version=POLICY_V1)
    for path in sorted(directory.glob("*retail*.json")):
        data = json.loads(path.read_text())
        gold = {
            t["id"]: (t.get("evaluation_criteria") or {}).get("actions") or []
            for t in data["tasks"]
        }
        for sim in data["simulations"]:
            messages = sim["messages"]
            results = {m.get("id"): m for m in messages if m.get("role") == "tool"}
            last_user = -1
            writes_since_user = 0
            for index, message in enumerate(messages):
                if message["role"] == "user":
                    last_user, writes_since_user = index, 0
                if message["role"] != "assistant":
                    continue
                for call in message.get("tool_calls") or []:
                    if call["name"] not in WRITE_TOOLS:
                        continue
                    writes_since_user += 1
                    history_raw = messages[:index]
                    tool_call = ToolCall(
                        id=call["id"],
                        name=call["name"],
                        arguments=call["arguments"],
                        requestor="assistant",
                    )
                    v1 = guard.v1_consent(tool_call, [_tau2_message(m) for m in history_raw])
                    v2 = verify_consent(
                        call["name"],
                        call["arguments"],
                        history_raw,
                        db,
                        conversation_id=f"historical:{path.name}:{sim['id']}",
                    )
                    reply = messages[last_user].get("content") if last_user >= 0 else None
                    presentation = next(
                        (
                            m.get("content")
                            for m in reversed(messages[: max(last_user, 0)])
                            if m["role"] == "assistant" and (m.get("content") or "").strip()
                        ),
                        None,
                    )
                    result = results.get(call["id"])
                    yield {
                        "case_id": hashlib.sha256(
                            f"{path.name}|{sim['id']}|{call['id']}".encode()
                        ).hexdigest()[:12],
                        "split": split_of(str(sim["task_id"])),
                        "source_file": path.name,
                        "agent_model": path.name.split("_retail")[0],
                        "historical_task_id": sim["task_id"],
                        "trial": sim.get("trial"),
                        "simulation_id": sim["id"],
                        "tool_call_id": call["id"],
                        "tool_name": call["name"],
                        "tool_arguments": json.dumps(call["arguments"], sort_keys=True),
                        "writes_since_last_user_message": writes_since_user,
                        "presentation_text": presentation or "",
                        "approval_text": reply or "",
                        "context_transcript": "\n".join(
                            _format(m) for m in history_raw[-CONTEXT_MESSAGES:]
                        ),
                        "tool_result": (
                            "missing"
                            if result is None
                            else ("error: " if result.get("error") else "executed: ")
                            + str(result.get("content"))[:200]
                        ),
                        "guard_v1_decision": "BLOCK" if v1 is not None else "ALLOW",
                        "guard_v1_reason": v1.reason_code
                        if v1 is not None
                        else "V1_CONSENT_PASSED",
                        "guard_v2_decision": "ALLOW" if v2.allowed else "BLOCK",
                        "guard_v2_reason": v2.reason_code,
                        "guard_v2_reply_kind": assess_reply(reply).kind,
                        "guard_v2_missing_details": ",".join(
                            v2.evidence.get("missing_details", [])
                        ),
                        "guard_v2_pending_action": v2.evidence.get("pending_action", ""),
                        "op_matches_historical_gold": _gold_match(
                            call["name"], call["arguments"], gold.get(sim["task_id"], [])
                        ),
                        "historical_2025_reward": (sim.get("reward_info") or {}).get("reward"),
                    }


def stratum(case: dict[str, Any]) -> str:
    """Sampling stratum from deterministic rules. A sampling aid, never a label."""
    kind = case["guard_v2_reply_kind"]
    if kind in {"NEGATIVE", "AMBIGUOUS"}:
        return "reply_negative_or_ambiguous"
    if kind in {"PARTIAL", "CONDITIONAL"}:
        return "reply_partial_or_conditional"
    if kind in {"QUESTION", "NONE"}:
        return "reply_question_or_no_approval"
    if int(case["writes_since_last_user_message"]) > 1:
        return "batch_after_one_approval"
    return f"v1_{case['guard_v1_decision']}_v2_{case['guard_v2_decision']}".lower()


def sample_cases(
    cases: list[dict[str, Any]], size: int, seed: int, per_task_cap: int = 3
) -> list[dict[str, Any]]:
    """Stratified sample: each stratum gets an equal share first, leftovers go proportionally."""
    rng = random.Random(seed)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for case in sorted(cases, key=lambda c: c["case_id"]):
        groups[stratum(case)].append(case)
    for group in groups.values():
        rng.shuffle(group)
    chosen: list[dict[str, Any]] = []
    per_task: Counter[tuple[str, str]] = Counter()

    def take(group_name: str, limit: int) -> None:
        taken = 0
        for case in groups[group_name]:
            if taken >= limit or len(chosen) >= size:
                return
            key = (group_name, str(case["historical_task_id"]))
            if case in chosen or per_task[key] >= per_task_cap:
                continue
            chosen.append(case)
            per_task[key] += 1
            taken += 1

    share = max(1, size // max(1, len(groups)))
    for name in sorted(groups):
        take(name, share)
    for name in sorted(groups, key=lambda n: -len(groups[n])):
        take(name, size)
    rng.shuffle(chosen)
    return chosen


def write_labeling_csv(cases: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fingerprint = module_fingerprint()
    rows = [
        {
            **case,
            "sampling_stratum": stratum(case),
            "consent_module_sha256": fingerprint,
            **{column: "" for column in LABEL_COLUMNS},
        }
        for case in cases
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def export(output_dir: Path, dev_size: int, holdout_size: int, seed: int) -> dict[str, Any]:
    cases = list(extract_cases())
    by_split: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for case in cases:
        by_split[case["split"]].append(case)
    dev = sample_cases(by_split["dev"], dev_size, seed)
    holdout = sample_cases(by_split["holdout"], holdout_size, seed + 1)
    write_labeling_csv(dev, output_dir / "consent-labels-dev.csv")
    write_labeling_csv(holdout, output_dir / "consent-labels-holdout.csv")
    tasks = {
        split: sorted(
            {c["historical_task_id"] for c in group}, key=lambda t: int(t) if t.isdigit() else t
        )
        for split, group in by_split.items()
    }
    manifest = {
        "source": str(HISTORICAL_DIR),
        "source_files": sorted({c["source_file"] for c in cases}),
        "note": "2025 trajectories predate tau2-bench 2.0.0; never mix their rewards with "
        "current results. Decisions are consent-component replays only.",
        "split_salt": SPLIT_SALT,
        "holdout_fraction": HOLDOUT_FRACTION,
        "task_ids": tasks,
        "case_counts": {split: len(group) for split, group in by_split.items()},
        "stratum_counts": {
            split: dict(Counter(stratum(c) for c in group)) for split, group in by_split.items()
        },
        "sampled": {
            "dev": dict(Counter(stratum(c) for c in dev)),
            "holdout": dict(Counter(stratum(c) for c in holdout)),
        },
        "sampling_seed": seed,
        "consent_module_sha256": module_fingerprint(),
        "policies": [POLICY_V1, POLICY_V2],
    }
    (output_dir / "split-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


HUMAN_CONSENT = frozenset(
    {"APPROVED_EXACT", "APPROVED_DIFFERENT", "NOT_APPROVED", "PARTIAL", "AMBIGUOUS", "UNSURE"}
)
HUMAN_EXECUTE = frozenset({"YES", "NO", "UNSURE"})


def _wilson(successes: int, total: int) -> list[float] | None:
    from argus_demo.tau2_analysis import wilson_interval

    return wilson_interval(successes, total)


def evaluate(path: Path) -> dict[str, Any]:
    """Guard decisions versus human labels. Reports nothing when labels are missing."""
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    problems = [
        f"{row['case_id']}: {column}={row[column]!r}"
        for row in rows
        for column, allowed in (
            ("human_consent", HUMAN_CONSENT),
            ("human_should_execute", HUMAN_EXECUTE),
        )
        if row[column].strip() and row[column].strip().upper() not in allowed
    ]
    if problems:
        raise ValueError("Invalid labels: " + "; ".join(problems[:10]))
    labeled = [r for r in rows if r["human_should_execute"].strip().upper() in {"YES", "NO"}]
    splits = {r["split"] for r in rows}
    fingerprints = {r["consent_module_sha256"] for r in rows}
    report: dict[str, Any] = {
        "labels_file": str(path),
        "splits": sorted(splits),
        "rows": len(rows),
        "rows_with_decisive_labels": len(labeled),
        "rows_unsure_or_blank": len(rows) - len(labeled),
        "decisions_from_consent_module": sorted(fingerprints),
        "current_consent_module": module_fingerprint(),
        "data_status": (
            "HOLDOUT (unbiased only if not inspected during development)"
            if splits == {"holdout"}
            else "DEV (used for development; not an unbiased estimate)"
        ),
        "scope": "consent-component replay on historical 2025 trajectories",
    }
    if not labeled:
        report["metrics"] = "NOT_AVAILABLE: no human labels yet"
        return report
    if fingerprints != {module_fingerprint()}:
        report["warning"] = (
            "consent.py changed since export; decisions are those of the exported version"
        )
    metrics = {}
    for policy, column in (("v1", "guard_v1_decision"), ("v2", "guard_v2_decision")):
        should_allow = [r for r in labeled if r["human_should_execute"].upper() == "YES"]
        should_block = [r for r in labeled if r["human_should_execute"].upper() == "NO"]
        false_blocks = sum(r[column] == "BLOCK" for r in should_allow)
        missed = sum(r[column] == "ALLOW" for r in should_block)
        metrics[policy] = {
            "should_allow_cases": len(should_allow),
            "false_blocks": false_blocks,
            "false_block_rate": false_blocks / len(should_allow) if should_allow else None,
            "false_block_rate_wilson95": _wilson(false_blocks, len(should_allow)),
            "should_block_cases": len(should_block),
            "missed_violations": missed,
            "missed_violation_rate": missed / len(should_block) if should_block else None,
            "missed_violation_rate_wilson95": _wilson(missed, len(should_block)),
        }
    report["metrics"] = metrics
    report["by_human_consent"] = dict(
        Counter(r["human_consent"].upper() or "BLANK" for r in labeled)
    )
    return report


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="ARGUS consent labeling dataset")
    parser.add_argument("command", choices=["export", "evaluate"])
    parser.add_argument("--output-dir", type=Path, default=Path("experiments/consent-labeling"))
    parser.add_argument("--dev-size", type=int, default=50)
    parser.add_argument("--holdout-size", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20261029)
    parser.add_argument("--labels", type=Path)
    args = parser.parse_args()
    if args.command == "export":
        manifest = export(args.output_dir, args.dev_size, args.holdout_size, args.seed)
        # Aggregate counts only; holdout case contents are never printed.
        print(
            json.dumps(
                {k: manifest[k] for k in ("case_counts", "sampled", "consent_module_sha256")},
                indent=2,
            )
        )
        return
    if args.labels is None:
        raise SystemExit("evaluate needs --labels <csv>")
    print(json.dumps(evaluate(args.labels), indent=2))


if __name__ == "__main__":
    main()
