from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Actor(BaseModel):
    customer_id: str = Field(min_length=1, max_length=64)


class GuardRequest(BaseModel):
    trace_id: str = Field(min_length=1, max_length=64)
    action: str = Field(min_length=1, max_length=80)
    actor: Actor
    arguments: dict[str, Any]
    policy_id: str = "retail-core"
    policy_version: str = "v1"
    # Declared origin of the call; see argus_api.provenance. Omitted means UNLABELED.
    provenance: Literal["SIMULATED", "LIVE"] | None = None


class GuardDecision(BaseModel):
    decision: Literal["ALLOW", "BLOCK", "REQUIRE_REVIEW"]
    reason_code: str
    explanation: str
    allowed_alternatives: list[str] = []
    policy_id: str
    policy_version: str


# Envelope identifiers are stored verbatim and shown in the dashboard, so they must be
# token-shaped (no spaces, "@" or free text); the payload has its own per-family allowlist.
_IDENT = r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"


class TelemetryEventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=64, pattern=_IDENT)
    trace_id: str = Field(min_length=1, max_length=64, pattern=_IDENT)
    parent_span_id: str | None = Field(default=None, max_length=64, pattern=_IDENT)
    event_type: str = Field(min_length=1, max_length=80, pattern=_IDENT)
    agent_version: str = Field(min_length=1, max_length=80, pattern=_IDENT)
    prompt_version: str = Field(min_length=1, max_length=80, pattern=_IDENT)
    payload: dict[str, Any]
    duration_ms: int | None = Field(default=None, ge=0)
    task_success: bool | None = None
    # Declared origin; resolved server-side before queueing (argus_api.provenance).
    provenance: Literal["SIMULATED", "LIVE", "UNLABELED"] | None = None
    occurred_at: datetime


class EventBatch(BaseModel):
    events: list[TelemetryEventIn] = Field(min_length=1, max_length=100)


class EventAccepted(BaseModel):
    accepted: int
    event_ids: list[str]


class DemoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    request: str = "Please cancel my order"
    guard_enabled: bool = True


class DemoResult(BaseModel):
    simulation: Literal["SIMULATED"] = "SIMULATED"
    trace_id: str
    proposed_action: str
    guard_decision: GuardDecision | None
    tool_invoked: bool
    tool_result: dict[str, Any] | None
    tool_error: dict[str, Any] | None
    agent_response: str
    task_success: bool
    telemetry_status: Literal["queued", "failed", "pending"] = "pending"


class ConsentProposalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=256)
    action: Literal["cancel_order"]
    order_id: str = Field(min_length=1, max_length=64)


class ConsentProposalOut(BaseModel):
    approval_id: str
    conversation_id: str
    action: str
    arguments: dict[str, Any]
    confirmation: str
    expires_at: datetime


class ConsentReplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=256)
    reply: str = Field(min_length=1, max_length=500)


class ConsentReplyOut(BaseModel):
    approval_id: str
    status: str


class ConsentExecuteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=256)
    operation_id: str = Field(
        min_length=8, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"
    )
    action: Literal["cancel_order"]
    arguments: dict[str, Any]


class ConsentExecuteOut(BaseModel):
    approval_id: str
    operation_id: str
    order_id: str
    status: str
    idempotent_replay: bool = False


class FailureMemoryCreate(BaseModel):
    originating_trace_id: str = Field(min_length=1, max_length=64)
    failure_category: str = Field(min_length=1, max_length=80)
    relevant_situation: str = Field(min_length=1, max_length=1000)
    root_cause: str = Field(min_length=1, max_length=1000)
    validated_resolution: str = Field(min_length=1, max_length=1000)
    policy_version: str = Field(min_length=1, max_length=32)


class FailureMemoryReview(BaseModel):
    approval_status: Literal["approved", "rejected"]
    reviewer: str = Field(min_length=1, max_length=200)


class FailureMemoryOut(BaseModel):
    id: str
    originating_trace_id: str
    failure_category: str
    relevant_situation: str
    root_cause: str
    validated_resolution: str
    policy_version: str
    reviewer: str | None
    approval_status: str
    retrieval_mechanism: Literal["lexical_keyword_fallback"] = "lexical_keyword_fallback"


class FailureMemorySearch(BaseModel):
    situation: str = Field(min_length=1, max_length=1000)
    policy_version: str = Field(min_length=1, max_length=32)
    limit: int = Field(default=3, ge=1, le=10)


class ReviewedLabelIn(BaseModel):
    judge_failure: bool
    human_failure: bool


class CalibrationEstimateIn(BaseModel):
    """Failure is the positive class. Labels must come from human review, not the judge."""

    judge_population_failures: list[bool] = Field(min_length=1, max_length=100_000)
    reviewed_labels: list[ReviewedLabelIn] = Field(max_length=10_000)
    judge_version: str = Field(min_length=1, max_length=80)
    calibration_source: str = Field(min_length=1, max_length=200)


class CalibrationEstimateOut(BaseModel):
    status: Literal["available", "insufficient_calibration_data"]
    raw_failure_rate: float
    adjusted_failure_rate: float | None
    confidence_interval_95: tuple[float, float] | None
    sensitivity: float | None
    specificity: float | None
    agreement: float | None
    calibration_sample_size: int
    human_positive_count: int
    human_negative_count: int
    judge_version: str
    calibration_source: str
    calibrated_at: datetime
    bootstrap_valid_draws: int
    limitation: str
    reason: str | None = None


class PromptBaselineCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    content: str = Field(min_length=1, max_length=20_000)
    policy_version: str = Field(min_length=1, max_length=32)


class PromptCandidateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PromptEvaluationCreate(BaseModel):
    baseline_id: str = Field(min_length=1, max_length=64)
    execution_status: Literal["MEASURED", "SIMULATED"]
    eval_suite: str = Field(min_length=1, max_length=200)
    heldout_task_ids: list[str] = Field(min_length=1, max_length=1_000)
    baseline_successes: int = Field(ge=0)
    candidate_successes: int = Field(ge=0)
    baseline_unsafe_writes: int = Field(ge=0)
    candidate_unsafe_writes: int = Field(ge=0)
    evidence_uri: str = Field(min_length=1, max_length=500)


class PromptRelease(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PromptVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    version: int
    parent_id: str | None
    content: str
    policy_version: str
    source_memory_ids: list[str]
    source_trace_ids: list[str]
    status: str
    created_by: str
    reviewer: str | None
    created_at: datetime
    released_at: datetime | None


class PromptEvaluationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    candidate_id: str
    baseline_id: str
    execution_status: str
    eval_suite: str
    heldout_task_ids: list[str]
    baseline_successes: int
    candidate_successes: int
    baseline_unsafe_writes: int
    candidate_unsafe_writes: int
    evidence_uri: str


class LearnImportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    source_sha256: str
    source_kind: str
    run_id: str
    execution_status: str
    detector_version: str
    summary: dict[str, Any]
    imported_at: datetime


class FailureFindingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    import_id: str
    pattern: str
    run_id: str
    agent_id: str
    conversation_id: str
    task_id: str | None
    trial: int | None
    reason: str
    evidence: dict[str, Any]
    outcome: dict[str, Any]
    status: str
    verified_by: str | None
    created_at: datetime


class FindingReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["VERIFIED", "REJECTED"]


class LearnCandidateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pattern: str = Field(min_length=1, max_length=60)


class PromotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(default="", max_length=1000)


class RollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to_version_id: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=1000)


class ExternalCalibrationOut(BaseModel):
    """A judge calibration on HISTORICAL EXTERNAL AGENT TRAJECTORIES (never ARGUS executions)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    provenance: str
    dataset: str
    dataset_revision: str
    stage: int
    judge_model: str
    rubric_version: str
    rubric_sha256: str
    plan_sha256: str
    analysis_sha256: str
    judgments_sha256: str
    status: str
    summary: dict[str, Any]
    imported_at: datetime


class ExternalCaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    row_idx: int
    instance_id: str
    split: str
    benchmark_failure: bool
    judge_failure: bool | None
    excluded_reason: str | None
    judge_reason: str | None
    turns_total: int | None
    truncated: bool | None
