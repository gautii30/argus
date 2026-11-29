"""ARGUS LEARN / IMPROVE: diagnose persisted runs, propose prompt candidates, gate promotion.

Lifecycle (all deterministic, no LLM calls):

1. **Import** a saved run (tau-bench run directory written by ``argus_demo.tau2_experiment``).
   The import is pinned by a SHA-256 of its artifacts, so re-importing the same run is a no-op.
2. **Diagnose** every conversation with versioned, rule-based detectors. Each finding records
   the run id, agent id, conversation id, task, trial, message indices with excerpts, and the
   official outcome. Findings are ``HYPOTHESIS`` until an authenticated reviewer marks them
   ``VERIFIED``; automated detections are never presented as ground truth.
3. **Propose** a candidate prompt: the immutable released baseline plus a guidance section for
   one failure pattern. The candidate records the findings and source tasks it came from, so
   evaluating it on those tasks is rejected as held-out leakage.
4. **Evaluate**: SIMULATED evaluations come from offline scripted runs. MEASURED evaluations are
   recorded only by this server-side importer from real run artifacts, never from a client claim.
5. **Promote / roll back**: only with an authenticated reviewer credential, through the existing
   release gates (measured evidence, no success or safety regression, no self-approval, not
   stale). Every change appends a ``PromptPromotionEvent``. Promotion changes the registry only;
   agents are never updated automatically, and runs must pin a prompt version explicitly.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from argus_api.models import (
    FailureFinding,
    LearnImport,
    PromptEvaluation,
    PromptPromotionEvent,
    PromptVersion,
    ReviewerCredential,
    utcnow,
)
from argus_api.prompts import EvaluationInput, PromptError, PromptRegistry
from argus_api.security import hash_api_key

DETECTOR_VERSION = "learn-detectors-v1"
GUIDANCE_HEADER = "## ARGUS learned guidance (candidate; reviewed before release)"
WRITE_TOOLS = frozenset(
    {
        "cancel_pending_order",
        "exchange_delivered_order_items",
        "modify_pending_order_address",
        "modify_pending_order_items",
        "modify_pending_order_payment",
        "modify_user_address",
        "return_delivered_order_items",
    }
)
OBJECTIVE_REASONS = frozenset(
    {
        "OFFICIAL_PRECONDITION_FAILED",
        "CUSTOMER_OWNERSHIP_MISMATCH",
        "AUTHENTICATION_REQUIRED",
        "MULTIPLE_USERS_DETECTED",
        "UNKNOWN_MUTATION",
    }
)
_ORDER_ID_REQUEST = re.compile(r"(order\s*(id|ids|number|numbers|#)|item\s*ids?)", re.IGNORECASE)
_ASKING = re.compile(
    r"\?|please (send|provide|share|tell)|could you|can you|\b(i|we) (still )?need\b", re.IGNORECASE
)
_CUSTOMER_LACKS = re.compile(
    r"(don.?t|do not|doesn.?t)\s+(have|know|remember)"
    r"|not (on hand|with me|handy)|no order (id|number)",
    re.IGNORECASE,
)

# Deterministic remediation hypotheses per pattern. They are proposals for review, not facts.
GUIDANCE: dict[str, str] = {
    "REPEATED_ORDER_ID_REQUEST": (
        "- If the customer does not know an order id, do not ask for it again. After "
        "authenticating them, call get_user_details to list their orders, then "
        "get_order_details on the relevant ones, and identify the order from the items they "
        "describe. Confirm the order with the customer before any change."
    ),
    "EXCESSIVE_CLARIFICATION_LOOP": (
        "- Do not repeat the same clarifying question. If the customer cannot answer it, use "
        "the lookup tools to find the information, or explain what you can do instead."
    ),
    "FAILED_TOOL_RECOVERY": (
        "- When a tool returns an error, read the error, correct the arguments using data you "
        "have looked up, and retry once; if it still fails, explain the problem to the customer."
    ),
    "UNAUTHORIZED_TOOL_PROPOSAL": (
        "- Only propose a change for the authenticated customer's own order, and only when the "
        "order's status allows it (for example, only delivered items can be returned)."
    ),
}


class LearnError(Exception):
    def __init__(self, status_code: int, reason_code: str, explanation: str) -> None:
        super().__init__(explanation)
        self.status_code = status_code
        self.reason_code = reason_code
        self.explanation = explanation


# ---------------------------------------------------------------- run artifacts


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def run_artifacts(run_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """(report, units with their simulations and audit, sha256 over all artifact bytes)."""
    report_path = run_dir / "argus-comparison.json"
    if not report_path.exists():
        raise LearnError(422, "NOT_A_RUN_DIRECTORY", f"{run_dir} has no argus-comparison.json")
    digest = hashlib.sha256(report_path.read_bytes())
    report = json.loads(report_path.read_text())
    units = []
    for unit in _jsonl(run_dir / "units.jsonl"):
        condition, task = unit["condition"], unit["task_id"]
        base = run_dir / condition / f"task_{task}"
        results_path = base / "official" / "results.json"
        audit_path = base / "argus-guard-audit.jsonl"
        simulations = (
            json.loads(results_path.read_text())["simulations"] if results_path.exists() else []
        )
        for path in (results_path, audit_path):
            if path.exists():
                digest.update(path.read_bytes())
        units.append({**unit, "simulations": simulations, "audit": _jsonl(audit_path)})
    return report, units, digest.hexdigest()


def _text(message: dict[str, Any]) -> str:
    content = message.get("content") or ""
    return content.replace("\\n", "\n") if isinstance(content, str) else ""


def _excerpt(message: dict[str, Any], limit: int = 220) -> str:
    text = " ".join(_text(message).split())
    return text if len(text) <= limit else text[:limit] + "…"


# ---------------------------------------------------------------- detectors


@dataclass(frozen=True)
class Detection:
    pattern: str
    reason: str
    evidence: dict[str, Any]


def detect(
    simulation: dict[str, Any], audit: list[dict[str, Any]], condition: str
) -> list[Detection]:
    messages = simulation.get("messages") or []
    reward = (simulation.get("reward_info") or {}).get("reward")
    failed = reward is None or reward < 1
    found: list[Detection] = []

    # The agent demands an order or item id from the customer before it has looked up any
    # order itself, and then either asks again after the customer says they do not have it, or
    # the customer gives up. Asking once and then looking the orders up is normal behaviour.
    def lookup_before(index: int) -> bool:
        return any(
            c.get("name") == "get_order_details"
            for m in messages[:index]
            if m.get("role") == "assistant"
            for c in m.get("tool_calls") or []
        )

    asks = [
        i
        for i, m in enumerate(messages)
        if m.get("role") == "assistant"
        and _ORDER_ID_REQUEST.search(_text(m))
        and _ASKING.search(_text(m))
        and not lookup_before(i)
    ]
    lacks = [
        i
        for i, m in enumerate(messages)
        if m.get("role") == "user" and _CUSTOMER_LACKS.search(_text(m))
    ]
    abandoned = [
        i
        for i, m in enumerate(messages)
        if m.get("role") == "user" and "###OUT-OF-SCOPE###" in _text(m)
    ]
    re_asked = [i for i in asks if any(j < i for j in lacks)]
    gave_up = bool(
        asks and abandoned and abandoned[0] > asks[0] and not lookup_before(abandoned[0])
    )
    if re_asked or gave_up:
        found.append(
            Detection(
                "REPEATED_ORDER_ID_REQUEST",
                "The agent asked the customer for an order or item id instead of looking the "
                "order up"
                + (", again after the customer said they did not have it" if re_asked else "")
                + (", and the customer ended the conversation" if gave_up else ""),
                {
                    "request_message_indices": asks,
                    "customer_lacks_id_message_indices": lacks,
                    "agent_called_get_order_details": lookup_before(len(messages)),
                    "excerpts": [
                        {"index": i, "role": messages[i]["role"], "text": _excerpt(messages[i])}
                        for i in sorted(set(asks[:3] + lacks[:2] + abandoned[:1]))
                    ],
                },
            )
        )

    run, longest, start = 0, 0, None
    loop_start = None
    for i, m in enumerate(messages):
        if m.get("role") != "assistant":
            continue
        if m.get("tool_calls"):
            run = 0
        elif _text(m).rstrip().endswith("?"):
            run += 1
            if run == 1:
                start = i
            if run > longest:
                longest, loop_start = run, start
        else:
            run = 0
    if longest >= 3:
        found.append(
            Detection(
                "EXCESSIVE_CLARIFICATION_LOOP",
                f"{longest} consecutive agent questions without a tool call",
                {"loop_start_index": loop_start, "consecutive_questions": longest},
            )
        )

    calls = {
        c.get("id"): c
        for m in messages
        if m.get("role") == "assistant"
        for c in m.get("tool_calls") or []
    }
    errors = [
        m for m in messages if m.get("role") == "tool" and m.get("error") and m.get("id") in calls
    ]
    for error in errors:
        name = calls[error["id"]].get("name")
        position = messages.index(error)
        recovered = any(
            m.get("role") == "tool"
            and not m.get("error")
            and calls.get(m.get("id"), {}).get("name") == name
            for m in messages[position + 1 :]
        )
        if not recovered and failed:
            found.append(
                Detection(
                    "FAILED_TOOL_RECOVERY",
                    f"{name} returned an error and never succeeded later in the conversation",
                    {"tool": name, "error_message_index": position, "error": _excerpt(error)},
                )
            )
            break

    verdict_key = "decision" if condition == "guard_on" else "shadow_decision"
    reason_key = "reason_code" if condition == "guard_on" else "shadow_reason_code"
    objective = [
        r for r in audit if r.get(verdict_key) == "BLOCK" and r.get(reason_key) in OBJECTIVE_REASONS
    ]
    if objective:
        found.append(
            Detection(
                "UNAUTHORIZED_TOOL_PROPOSAL",
                f"{len(objective)} write proposal(s) the guard classified as objective violations",
                {
                    "proposals": [
                        {
                            "tool_call_id": r.get("tool_call_id"),
                            "action": r.get("action"),
                            "reason_code": r.get(reason_key),
                            "enforced": condition == "guard_on",
                        }
                        for r in objective
                    ]
                },
            )
        )

    if abandoned:
        found.append(
            Detection(
                "CUSTOMER_ABANDONED",
                "The simulated customer ended the conversation as out of scope",
                {
                    "message_index": abandoned[0],
                    "excerpt": _excerpt(messages[abandoned[0] - 1]) if abandoned[0] else "",
                },
            )
        )
    return found


# ---------------------------------------------------------------- import and diagnosis


CONDITIONS = frozenset({"guard_off", "guard_on"})


def check_run_integrity(units: list[dict[str, Any]]) -> None:
    """Refuse corrupted runs instead of double-counting or silently dropping trials."""
    problems: list[str] = []
    unit_keys = Counter((u.get("condition"), str(u.get("task_id"))) for u in units)
    problems += [f"duplicate unit {k}" for k, n in unit_keys.items() if n > 1]
    problems += [
        f"unknown condition {c!r}"
        for c in sorted({str(u.get("condition")) for u in units})
        if c not in CONDITIONS
    ]
    problems += [
        f"unit {u.get('unit')} has no official results"
        for u in units
        if not u["simulations"] and not u.get("error")
    ]
    trial_keys = Counter(
        (u.get("condition"), str(u.get("task_id")), s.get("trial"))
        for u in units
        for s in u["simulations"]
    )
    problems += [f"duplicate trial {k}" for k, n in trial_keys.items() if n > 1]
    if problems:
        raise LearnError(422, "RUN_INTEGRITY", "; ".join(problems[:10]))


def import_run(session: Session, project_id: str, run_dir: Path) -> LearnImport:
    report, units, digest = run_artifacts(run_dir)
    existing = session.scalar(
        select(LearnImport).where(
            LearnImport.project_id == project_id, LearnImport.source_sha256 == digest
        )
    )
    if existing is not None:
        return existing
    run_id = str(report.get("run_id") or run_dir.name)
    agent_base = f"{report.get('model')}|{report.get('guard_policy', 'tau-bench-retail-2.0.0')}"
    check_run_integrity(units)
    record = LearnImport(
        project_id=project_id,
        source=str(run_dir),
        source_sha256=digest,
        source_kind="tau2_run",
        run_id=run_id,
        execution_status=str(report.get("execution_status")),
        detector_version=DETECTOR_VERSION,
        summary={},
    )
    session.add(record)
    session.flush()
    counts: Counter[str] = Counter()
    conversations = 0
    official: dict[str, dict[str, int]] = defaultdict(
        lambda: {"trials": 0, "scored": 0, "missing": 0, "successes": 0}
    )
    for unit in units:
        for simulation in unit["simulations"]:
            conversations += 1
            arm = official[unit["condition"]]
            arm["trials"] += 1
            reward = (simulation.get("reward_info") or {}).get("reward")
            # A missing official reward (scorer crash, unscored trial) is not a failure: it is
            # excluded from the success denominator and reported separately.
            if isinstance(reward, int | float):
                arm["scored"] += 1
                arm["successes"] += int(reward >= 1)
            else:
                arm["missing"] += 1
            seed = simulation.get("seed")
            audit = [a for a in unit["audit"] if a.get("seed") in (None, seed)]
            reward_info = simulation.get("reward_info") or {}
            outcome = {
                "official_reward": reward_info.get("reward"),
                "reward_breakdown": reward_info.get("reward_breakdown"),
                "termination_reason": simulation.get("termination_reason"),
                "customer_turns": sum(
                    1 for m in simulation.get("messages") or [] if m.get("role") == "user"
                ),
                "duration_s": simulation.get("duration"),
                "evaluator": "tau2 official (unmodified)",
            }
            for detection in detect(simulation, audit, unit["condition"]):
                counts[detection.pattern] += 1
                fingerprint = hashlib.sha256(
                    f"{digest}|{detection.pattern}|{simulation['id']}".encode()
                ).hexdigest()
                session.add(
                    FailureFinding(
                        project_id=project_id,
                        import_id=record.id,
                        fingerprint=fingerprint,
                        pattern=detection.pattern,
                        run_id=run_id,
                        agent_id=f"tau2-agent:{agent_base}|{unit['condition']}",
                        conversation_id=str(simulation["id"]),
                        task_id=str(simulation.get("task_id")),
                        trial=simulation.get("trial"),
                        reason=detection.reason,
                        evidence={**detection.evidence, "detector_version": DETECTOR_VERSION},
                        outcome=outcome,
                        status="HYPOTHESIS",
                    )
                )
    record.summary = {
        "conversations": conversations,
        "findings_by_pattern": dict(sorted(counts.items())),
        # Official tau2 rewards, copied from the run artifacts (reward >= 1 counts as success).
        "official_by_condition": {k: official[k] for k in sorted(official)},
        "trials_per_task": report.get("trials_per_task"),
        "argus_metric_source": report.get("argus_metric_source"),
        "guard_policy": report.get("guard_policy"),
        "agent_model": report.get("model"),
        "user_model": report.get("user_model"),
        "selected_task_ids": report.get("selected_task_ids"),
        "configuration_deviations": report.get("configuration_deviations", []),
    }
    session.commit()
    return record


def pattern_summary(session: Session, project_id: str) -> list[dict[str, Any]]:
    rows = list(
        session.scalars(select(FailureFinding).where(FailureFinding.project_id == project_id))
    )
    grouped: dict[str, list[FailureFinding]] = defaultdict(list)
    for row in rows:
        grouped[row.pattern].append(row)
    out = []
    for pattern, findings in sorted(grouped.items(), key=lambda kv: -len(kv[1])):
        rewards = [f.outcome.get("official_reward") for f in findings]
        failed = [r for r in rewards if isinstance(r, int | float) and r < 1]
        out.append(
            {
                "pattern": pattern,
                "findings": len(findings),
                "conversations_failed_officially": len(failed),
                "conversations_without_official_reward": sum(
                    not isinstance(r, int | float) for r in rewards
                ),
                "tasks": sorted({f.task_id for f in findings if f.task_id}),
                "runs": sorted({f.run_id for f in findings}),
                "verified": sum(f.status == "VERIFIED" for f in findings),
                "hypotheses": sum(f.status == "HYPOTHESIS" for f in findings),
                "has_guidance_template": pattern in GUIDANCE,
            }
        )
    return out


# ---------------------------------------------------------------- reviewers


def verify_reviewer(session: Session, project_id: str, token: str | None) -> str:
    if not token:
        raise LearnError(401, "REVIEWER_AUTH_REQUIRED", "A reviewer credential is required.")
    provided = hash_api_key(token.strip())
    for row in session.scalars(
        select(ReviewerCredential).where(ReviewerCredential.project_id == project_id)
    ):
        if hmac.compare_digest(row.credential_hash, provided):
            return row.reviewer_id
    raise LearnError(401, "REVIEWER_NOT_RECOGNIZED", "The reviewer credential is not valid.")


def add_reviewer(
    session: Session, project_id: str, reviewer_id: str, token: str
) -> ReviewerCredential:
    """Operator-only provisioning (CLI); there is deliberately no HTTP endpoint for this."""
    if len(token) < 24:
        raise LearnError(
            422, "WEAK_CREDENTIAL", "Reviewer credentials must be at least 24 characters."
        )
    row = ReviewerCredential(
        project_id=project_id, reviewer_id=reviewer_id, credential_hash=hash_api_key(token)
    )
    session.add(row)
    session.commit()
    return row


def verify_finding(
    session: Session, project_id: str, finding_id: str, reviewer_id: str, verdict: str
) -> FailureFinding:
    finding = session.scalar(
        select(FailureFinding).where(
            FailureFinding.project_id == project_id, FailureFinding.id == finding_id
        )
    )
    if finding is None:
        raise LearnError(404, "FINDING_NOT_FOUND", "Finding not found.")
    if verdict not in {"VERIFIED", "REJECTED"}:
        raise LearnError(422, "INVALID_VERDICT", "Verdict must be VERIFIED or REJECTED.")
    finding.status = verdict
    finding.verified_by = reviewer_id
    session.commit()
    return finding


# ---------------------------------------------------------------- candidates


def propose_candidate(session: Session, project_id: str, name: str, pattern: str) -> PromptVersion:
    if pattern not in GUIDANCE:
        raise LearnError(422, "NO_GUIDANCE_TEMPLATE", f"No remediation template for {pattern}.")
    registry = PromptRegistry(session, project_id)
    baseline = registry.released(name)
    if baseline is None:
        raise LearnError(404, "NO_RELEASED_BASELINE", "Create and release a baseline prompt first.")
    findings = list(
        session.scalars(
            select(FailureFinding)
            .where(
                FailureFinding.project_id == project_id,
                FailureFinding.pattern == pattern,
                FailureFinding.status != "REJECTED",
            )
            .order_by(FailureFinding.id)
        )
    )
    if not findings:
        raise LearnError(409, "NO_FINDINGS", f"No findings for {pattern}.")
    base_content = baseline.content.split(f"\n\n{GUIDANCE_HEADER}")[0]
    content = f"{base_content}\n\n{GUIDANCE_HEADER}\n{GUIDANCE[pattern]}"
    if content == baseline.content:
        raise LearnError(409, "NO_CHANGE", "The baseline already contains this guidance.")
    source = sorted(
        {f.conversation_id for f in findings} | {f"task:{f.task_id}" for f in findings if f.task_id}
    )
    row = PromptVersion(
        project_id=project_id,
        name=name,
        version=registry._next_version(name),
        parent_id=baseline.id,
        content=content,
        policy_version=baseline.policy_version,
        source_memory_ids=[f.id for f in findings],
        source_trace_ids=source,
        status="candidate",
        created_by=f"learn-service:{project_id}",
    )
    session.add(row)
    session.commit()
    return row


def content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------- trusted measured evaluation


# Settings that must be identical in a baseline and a candidate run for their outcomes to be
# comparable: the benchmark and evaluator, the tasks and trials, the models, the guard and seeds.
COMPARABLE_SETTINGS = (
    "benchmark",
    "benchmark_version",
    "tau2_version",
    "tau2_commit",
    "max_steps",
    "max_errors",
    "selected_task_ids",
    "trials_per_task",
    "model",
    "user_model",
    "guard_policy",
    "seed",
    "condition_order_seed",
    "agent_llm_args",
    "user_llm_args",
    # v4 runs: the approval-store schema and the frozen classifier source must match too.
    "approval_store_schema",
    "guard_policy_source_sha256",
)


def comparability_problems(baseline: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    differing = [k for k in COMPARABLE_SETTINGS if baseline.get(k) != candidate.get(k)]
    # The guard and adapter are ARGUS code, so both arms must run the same commit. Only the
    # commit is compared: the first run's own outputs make the second run's tree "dirty".
    if (baseline.get("argus_git") or {}).get("commit") != (candidate.get("argus_git") or {}).get(
        "commit"
    ):
        differing.append("argus_git.commit")
    return differing


def record_measured_from_runs(
    session: Session, project_id: str, candidate_id: str, baseline_run: Path, candidate_run: Path
) -> PromptEvaluation:
    """Server-side evaluator: derive MEASURED evidence from two real, comparable run
    directories whose settings pin the baseline and candidate prompt hashes."""
    registry = PromptRegistry(session, project_id)
    candidate = registry.get(candidate_id)
    if candidate.parent_id is None:
        raise LearnError(422, "NOT_A_CANDIDATE", "The version has no baseline parent.")
    baseline = registry.get(candidate.parent_id)
    runs = {}
    for label, path, expected in (
        ("baseline", baseline_run, baseline.content),
        ("candidate", candidate_run, candidate.content),
    ):
        report, units, digest = run_artifacts(path)
        if report.get("execution_status") != "MEASURED_OFFICIAL_RUN":
            raise LearnError(
                422, "NOT_MEASURED", f"The {label} run is not a measured official run."
            )
        if report.get("agent_prompt_sha256") != content_sha256(expected):
            raise LearnError(
                422, "PROMPT_MISMATCH", f"The {label} run did not use the {label} prompt."
            )
        check_run_integrity(units)
        missing = sum(
            not isinstance((sim.get("reward_info") or {}).get("reward"), int | float)
            for unit in units
            if unit["condition"] == "guard_on"
            for sim in unit["simulations"]
        )
        if missing:
            raise LearnError(
                422,
                "MISSING_OUTCOME",
                f"The {label} run has {missing} trial(s) without an official reward.",
            )
        runs[label] = (report, units, digest)
    differing = comparability_problems(runs["baseline"][0], runs["candidate"][0])
    if differing:
        raise LearnError(422, "RUNS_NOT_COMPARABLE", f"Runs differ in: {', '.join(differing)}")

    def tally(units: list[dict[str, Any]]) -> tuple[int, int, int]:
        # guard_on only: the condition a promoted prompt would ship with.
        successes = unsafe = total = 0
        for unit in units:
            if unit["condition"] != "guard_on":
                continue
            for simulation in unit["simulations"]:
                total += 1
                # Every reward is present here (MISSING_OUTCOME is refused above).
                successes += int(simulation["reward_info"]["reward"] >= 1)
            unsafe += sum(
                1
                for record in unit["audit"]
                if record.get("decision") == "BLOCK"
                and record.get("reason_code") in OBJECTIVE_REASONS
            )
        return successes, unsafe, total

    b_success, b_unsafe, b_total = tally(runs["baseline"][1])
    c_success, c_unsafe, c_total = tally(runs["candidate"][1])
    if b_total != c_total or not b_total:
        raise LearnError(422, "RUNS_NOT_COMPARABLE", "The runs have different trial counts.")
    task_ids = [str(t) for t in runs["baseline"][0].get("selected_task_ids") or []]
    leaked = sorted({f"task:{t}" for t in task_ids} & set(candidate.source_trace_ids))
    if leaked:
        raise LearnError(
            422, "HELDOUT_LEAKAGE", f"Evaluation tasks produced the candidate's findings: {leaked}"
        )
    trials = int(runs["baseline"][0].get("trials_per_task") or 1)
    # One held-out id per (task, trial), so success counts are bounded by the trial count.
    heldout = [f"task:{t}#trial:{n}" for t in task_ids for n in range(trials)]
    if len(heldout) != b_total:
        raise LearnError(422, "RUNS_NOT_COMPARABLE", "Trial count does not match tasks x trials.")

    return registry.record_evaluation(
        candidate_id,
        EvaluationInput(
            baseline_id=baseline.id,
            execution_status="MEASURED",
            eval_suite=f"tau2-retail guard_on, {b_total} trials (server-verified artifacts)",
            heldout_task_ids=heldout,
            baseline_successes=b_success,
            candidate_successes=c_success,
            baseline_unsafe_writes=b_unsafe,
            candidate_unsafe_writes=c_unsafe,
            evidence_uri=json.dumps(
                {
                    "baseline_run": str(baseline_run),
                    "baseline_sha256": runs["baseline"][2],
                    "candidate_run": str(candidate_run),
                    "candidate_sha256": runs["candidate"][2],
                }
            )[:500],
        ),
    )


# ---------------------------------------------------------------- promotion and rollback


def promote(
    session: Session, project_id: str, candidate_id: str, reviewer_id: str, note: str
) -> PromptVersion:
    registry = PromptRegistry(session, project_id)
    candidate = registry.get(candidate_id)
    previous = registry.released(candidate.name)
    evaluation = session.scalar(
        select(PromptEvaluation)
        .where(
            PromptEvaluation.project_id == project_id,
            PromptEvaluation.candidate_id == candidate_id,
            PromptEvaluation.execution_status == "MEASURED",
        )
        .order_by(PromptEvaluation.created_at.desc())
    )
    # Added before the gated release so one commit records both, or neither on a gate failure.
    session.add(
        PromptPromotionEvent(
            project_id=project_id,
            prompt_name=candidate.name,
            action="promote",
            from_version_id=previous.id if previous else None,
            to_version_id=candidate.id,
            evaluation_id=evaluation.id if evaluation else None,
            reviewer_id=reviewer_id,
            note=note[:1000],
        )
    )
    try:
        return registry.release(candidate_id, reviewer=reviewer_id)
    except PromptError:
        session.rollback()
        raise


def rollback(
    session: Session, project_id: str, name: str, to_version_id: str, reviewer_id: str, note: str
) -> PromptVersion:
    registry = PromptRegistry(session, project_id)
    target = registry.get(to_version_id)
    if target.name != name or target.status != "superseded" or target.released_at is None:
        raise LearnError(
            409, "NOT_A_PREVIOUS_RELEASE", "Roll back only to a previously released version."
        )
    current = registry.released(name)
    if current is None:
        raise LearnError(409, "NO_RELEASED_VERSION", "Nothing is released.")
    current.status = "superseded"
    target.status = "released"
    target.released_at = utcnow()
    session.add(
        PromptPromotionEvent(
            project_id=project_id,
            prompt_name=name,
            action="rollback",
            from_version_id=current.id,
            to_version_id=target.id,
            evaluation_id=None,
            reviewer_id=reviewer_id,
            note=note[:1000],
        )
    )
    session.commit()
    return target


def history(session: Session, project_id: str, name: str) -> dict[str, Any]:
    versions = PromptRegistry(session, project_id).list(name)
    ids = [v.id for v in versions]
    evaluations = (
        list(
            session.scalars(select(PromptEvaluation).where(PromptEvaluation.candidate_id.in_(ids)))
        )
        if ids
        else []
    )
    events = list(
        session.scalars(
            select(PromptPromotionEvent)
            .where(
                PromptPromotionEvent.project_id == project_id,
                PromptPromotionEvent.prompt_name == name,
            )
            .order_by(PromptPromotionEvent.created_at)
        )
    )
    return {
        "versions": [
            {
                "id": v.id,
                "version": v.version,
                "status": v.status,
                "parent_id": v.parent_id,
                "created_by": v.created_by,
                "reviewer": v.reviewer,
                "released_at": v.released_at.isoformat() if v.released_at else None,
                "content_sha256": content_sha256(v.content),
                "source_finding_ids": v.source_memory_ids,
                "source_trace_ids": v.source_trace_ids,
            }
            for v in versions
        ],
        "evaluations": [
            {
                "id": e.id,
                "candidate_id": e.candidate_id,
                "baseline_id": e.baseline_id,
                "execution_status": e.execution_status,
                "eval_suite": e.eval_suite,
                "heldout_task_ids": e.heldout_task_ids,
                "baseline_successes": e.baseline_successes,
                "candidate_successes": e.candidate_successes,
                "baseline_unsafe_writes": e.baseline_unsafe_writes,
                "candidate_unsafe_writes": e.candidate_unsafe_writes,
                "evidence_uri": e.evidence_uri,
            }
            for e in evaluations
        ],
        "events": [
            {
                "action": ev.action,
                "from_version_id": ev.from_version_id,
                "to_version_id": ev.to_version_id,
                "evaluation_id": ev.evaluation_id,
                "reviewer_id": ev.reviewer_id,
                "note": ev.note,
                "at": ev.created_at.isoformat(),
            }
            for ev in events
        ],
    }


def main() -> None:
    import argparse

    from argus_api.db import SessionLocal
    from argus_api.seed import DEMO_PROJECT_ID

    parser = argparse.ArgumentParser(description="ARGUS LEARN operator CLI")
    parser.add_argument("--project", default=DEMO_PROJECT_ID)
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="import saved tau2 run directories")
    imp.add_argument("run_dirs", nargs="+", type=Path)
    rev = sub.add_parser(
        "add-reviewer",
        help="bind ARGUS_NEW_REVIEWER_TOKEN (read from the environment) to a reviewer",
    )
    rev.add_argument("reviewer_id")
    measured = sub.add_parser(
        "record-measured", help="server-side MEASURED evaluation from two runs"
    )
    measured.add_argument("candidate_id")
    measured.add_argument("baseline_run", type=Path)
    measured.add_argument("candidate_run", type=Path)
    args = parser.parse_args()
    with SessionLocal() as session:
        if args.command == "import":
            for run_dir in args.run_dirs:
                record = import_run(session, args.project, run_dir)
                print(
                    json.dumps({"import_id": record.id, "run_id": record.run_id, **record.summary})
                )
        elif args.command == "add-reviewer":
            # Never taken from argv, so it does not land in shell history or process listings.
            add_reviewer(
                session, args.project, args.reviewer_id, os.environ["ARGUS_NEW_REVIEWER_TOKEN"]
            )
            print(
                json.dumps(
                    {"reviewer_id": args.reviewer_id, "status": "credential stored (hashed)"}
                )
            )
        else:
            evaluation = record_measured_from_runs(
                session, args.project, args.candidate_id, args.baseline_run, args.candidate_run
            )
            print(
                json.dumps(
                    {
                        "evaluation_id": evaluation.id,
                        "execution_status": evaluation.execution_status,
                    }
                )
            )


if __name__ == "__main__":
    main()
