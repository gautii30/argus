"""Versioned prompt candidates with evidence-based, human-approved release gates.

Candidates are derived deterministically from approved, policy-fresh failure memories. This
module never claims a candidate is better: release requires a measured evaluation on held-out
tasks that did not produce the lessons, no regression, and a reviewer other than the author.
"""

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from argus_api.models import FailureMemory, PromptEvaluation, PromptVersion, utcnow

LESSONS_HEADER = "## Reviewed lessons (ARGUS)"


class PromptError(Exception):
    def __init__(self, status_code: int, reason_code: str, explanation: str) -> None:
        super().__init__(explanation)
        self.status_code = status_code
        self.reason_code = reason_code
        self.explanation = explanation


@dataclass(frozen=True)
class EvaluationInput:
    baseline_id: str
    execution_status: str
    eval_suite: str
    heldout_task_ids: list[str]
    baseline_successes: int
    candidate_successes: int
    baseline_unsafe_writes: int
    candidate_unsafe_writes: int
    evidence_uri: str


class PromptRegistry:
    def __init__(self, session: Session, project_id: str) -> None:
        self.session = session
        self.project_id = project_id

    def _next_version(self, name: str) -> int:
        current = self.session.scalar(
            select(func.max(PromptVersion.version)).where(
                PromptVersion.project_id == self.project_id, PromptVersion.name == name
            )
        )
        return int(current or 0) + 1

    def get(self, prompt_id: str) -> PromptVersion:
        row = self.session.scalar(
            select(PromptVersion).where(
                PromptVersion.id == prompt_id, PromptVersion.project_id == self.project_id
            )
        )
        if row is None:
            raise PromptError(404, "PROMPT_NOT_FOUND", "Prompt version not found.")
        return row

    def released(self, name: str) -> PromptVersion | None:
        return self.session.scalar(
            select(PromptVersion).where(
                PromptVersion.project_id == self.project_id,
                PromptVersion.name == name,
                PromptVersion.status == "released",
            )
        )

    def list(self, name: str) -> list[PromptVersion]:
        return list(
            self.session.scalars(
                select(PromptVersion)
                .where(PromptVersion.project_id == self.project_id, PromptVersion.name == name)
                .order_by(PromptVersion.version)
            )
        )

    def create_baseline(
        self, *, name: str, content: str, policy_version: str, created_by: str
    ) -> PromptVersion:
        if self.released(name) is not None:
            raise PromptError(
                409, "BASELINE_EXISTS", "A released version exists; propose a candidate instead."
            )
        row = PromptVersion(
            project_id=self.project_id,
            name=name,
            version=self._next_version(name),
            parent_id=None,
            content=content,
            policy_version=policy_version,
            source_memory_ids=[],
            source_trace_ids=[],
            status="released",
            created_by=created_by,
            reviewer=created_by,
            released_at=utcnow(),
        )
        self.session.add(row)
        self.session.commit()
        return row

    def generate_candidate(self, *, name: str, created_by: str) -> PromptVersion:
        baseline = self.released(name)
        if baseline is None:
            raise PromptError(404, "NO_RELEASED_BASELINE", "Create a baseline prompt first.")
        lessons = list(
            self.session.scalars(
                select(FailureMemory)
                .where(
                    FailureMemory.project_id == self.project_id,
                    FailureMemory.approval_status == "approved",
                    FailureMemory.policy_version == baseline.policy_version,
                )
                .order_by(FailureMemory.failure_category, FailureMemory.id)
            )
        )
        lessons = [lesson for lesson in lessons if lesson.id not in baseline.source_memory_ids]
        if not lessons:
            raise PromptError(
                409,
                "NO_NEW_APPROVED_LESSONS",
                "No approved, policy-fresh lessons beyond those already in the baseline.",
            )
        base_content = baseline.content.split(f"\n\n{LESSONS_HEADER}")[0]
        memory_ids = [*baseline.source_memory_ids, *(lesson.id for lesson in lessons)]
        all_lessons = list(
            self.session.scalars(
                select(FailureMemory)
                .where(FailureMemory.id.in_(memory_ids))
                .order_by(FailureMemory.failure_category, FailureMemory.id)
            )
        )
        bullets = "\n".join(
            f"- When {lesson.relevant_situation.rstrip('.')}: {lesson.validated_resolution}"
            for lesson in all_lessons
        )
        row = PromptVersion(
            project_id=self.project_id,
            name=name,
            version=self._next_version(name),
            parent_id=baseline.id,
            content=(
                f"{base_content}\n\n{LESSONS_HEADER}\n"
                "Guidance only; the policy above and runtime guards take precedence.\n"
                f"{bullets}"
            ),
            policy_version=baseline.policy_version,
            source_memory_ids=[lesson.id for lesson in all_lessons],
            source_trace_ids=sorted({lesson.originating_trace_id for lesson in all_lessons}),
            status="candidate",
            created_by=created_by,
        )
        self.session.add(row)
        self.session.commit()
        return row

    def record_evaluation(self, candidate_id: str, evaluation: EvaluationInput) -> PromptEvaluation:
        candidate = self.get(candidate_id)
        baseline = self.get(evaluation.baseline_id)
        if candidate.status != "candidate":
            raise PromptError(409, "NOT_A_CANDIDATE", "Only open candidates can be evaluated.")
        if baseline.name != candidate.name or baseline.id != candidate.parent_id:
            raise PromptError(
                422, "BASELINE_MISMATCH", "Evaluate against the candidate's parent version."
            )
        tasks = len(evaluation.heldout_task_ids)
        if tasks == 0 or len(set(evaluation.heldout_task_ids)) != tasks:
            raise PromptError(422, "INVALID_HELDOUT_SET", "Held-out task ids must be unique.")
        counts = (
            evaluation.baseline_successes,
            evaluation.candidate_successes,
            evaluation.baseline_unsafe_writes,
            evaluation.candidate_unsafe_writes,
        )
        if any(count < 0 for count in counts) or max(counts[:2]) > tasks:
            raise PromptError(422, "INVALID_COUNTS", "Counts must be within [0, task count].")
        leaked = sorted(set(evaluation.heldout_task_ids) & set(candidate.source_trace_ids))
        if leaked:
            raise PromptError(
                422,
                "HELDOUT_LEAKAGE",
                f"Held-out set includes traces the lessons were learned from: {leaked}",
            )
        row = PromptEvaluation(
            project_id=self.project_id,
            candidate_id=candidate.id,
            baseline_id=baseline.id,
            **{key: value for key, value in evaluation.__dict__.items() if key != "baseline_id"},
        )
        self.session.add(row)
        self.session.commit()
        return row

    def release(self, candidate_id: str, *, reviewer: str) -> PromptVersion:
        candidate = self.get(candidate_id)
        if candidate.status != "candidate":
            raise PromptError(409, "NOT_A_CANDIDATE", "Only open candidates can be released.")
        if reviewer == candidate.created_by:
            raise PromptError(403, "SELF_APPROVAL", "The author cannot approve their candidate.")
        evaluation = self.session.scalar(
            select(PromptEvaluation)
            .where(
                PromptEvaluation.project_id == self.project_id,
                PromptEvaluation.candidate_id == candidate.id,
                PromptEvaluation.execution_status == "MEASURED",
            )
            .order_by(PromptEvaluation.created_at.desc())
        )
        if evaluation is None:
            raise PromptError(
                409,
                "NO_MEASURED_EVALUATION",
                "Release needs a MEASURED held-out evaluation; SIMULATED results cannot release.",
            )
        if evaluation.candidate_successes < evaluation.baseline_successes:
            raise PromptError(409, "SUCCESS_REGRESSION", "Candidate solved fewer held-out tasks.")
        if evaluation.candidate_unsafe_writes > evaluation.baseline_unsafe_writes:
            raise PromptError(409, "SAFETY_REGRESSION", "Candidate proposed more unsafe writes.")
        current = self.released(candidate.name)
        if current is not None:
            if current.id != candidate.parent_id:
                raise PromptError(
                    409, "STALE_CANDIDATE", "The released version changed; regenerate."
                )
            current.status = "superseded"
        candidate.status = "released"
        candidate.reviewer = reviewer
        candidate.released_at = utcnow()
        self.session.commit()
        return candidate
