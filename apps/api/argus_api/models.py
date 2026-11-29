from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from argus_api.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(200))


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    total_cents: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    items: Mapped[list[OrderItem]] = relationship(cascade="all, delete-orphan")
    payments: Mapped[list[Payment]] = relationship(cascade="all, delete-orphan")
    refunds: Mapped[list[Refund]] = relationship(cascade="all, delete-orphan")


class OrderItem(Base):
    __tablename__ = "order_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("item"))
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    sku: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price_cents: Mapped[int] = mapped_column(Integer)


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("pay"))
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), default="captured")


class Refund(Base):
    __tablename__ = "refunds"
    __table_args__ = (UniqueConstraint("order_id", "idempotency_key"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("refund"))
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), default="issued")
    idempotency_key: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ActionHistory(Base):
    __tablename__ = "action_history"
    __table_args__ = (UniqueConstraint("project_id", "idempotency_key"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("action"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    actor_customer_id: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(80), index=True)
    order_id: Mapped[str | None] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class GuardDecisionRecord(Base):
    __tablename__ = "guard_decisions"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("decision")
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    trace_id: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(80), index=True)
    decision: Mapped[str] = mapped_column(String(20), index=True)
    reason_code: Mapped[str] = mapped_column(String(80))
    explanation: Mapped[str] = mapped_column(String(500))
    policy_id: Mapped[str] = mapped_column(String(80))
    policy_version: Mapped[str] = mapped_column(String(32))
    arguments_redacted: Mapped[dict[str, Any]] = mapped_column(JSON)
    # SIMULATED | LIVE | UNLABELED (argus_api.provenance); populations are never mixed.
    provenance: Mapped[str] = mapped_column(
        String(16), default="UNLABELED", server_default="UNLABELED", index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TelemetryEvent(Base):
    __tablename__ = "telemetry_events"
    __table_args__ = (
        UniqueConstraint("project_id", "event_id"),
        Index("ix_events_project_created", "project_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("evtrow"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    event_id: Mapped[str] = mapped_column(String(64))
    trace_id: Mapped[str] = mapped_column(String(64), index=True)
    parent_span_id: Mapped[str | None] = mapped_column(String(64))
    event_type: Mapped[str] = mapped_column(String(80), index=True)
    agent_version: Mapped[str] = mapped_column(String(80))
    prompt_version: Mapped[str] = mapped_column(String(80))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    task_success: Mapped[bool | None] = mapped_column(Boolean)
    provenance: Mapped[str] = mapped_column(
        String(16), default="UNLABELED", server_default="UNLABELED", index=True
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ActorCredential(Base):
    """Server-side binding from an opaque credential to a project-scoped actor."""

    __tablename__ = "actor_credentials"
    __table_args__ = (UniqueConstraint("project_id", "actor_id"),)

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("actor_credential")
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    credential_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConsentApproval(Base):
    """Durable, exact-operation consent state.

    ``claimed`` is an authorization reservation. ``consumed`` means the guarded operation is
    known to have completed. A unique operation id prevents a different request from taking an
    already claimed approval.
    """

    __tablename__ = "consent_approvals"
    __table_args__ = (
        UniqueConstraint("project_id", "operation_id"),
        Index(
            "ix_consent_binding",
            "project_id",
            "conversation_id",
            "actor_id",
            "canonical_action",
            "status",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("approval")
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    conversation_id: Mapped[str] = mapped_column(String(256), index=True)
    actor_id: Mapped[str] = mapped_column(String(128), index=True)
    actor_source: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(128))
    arguments_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    canonical_action: Mapped[str] = mapped_column(String(4000))
    confirmation_fingerprint: Mapped[str] = mapped_column(String(64))
    shown_from_index: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    reply_class: Mapped[str | None] = mapped_column(String(16))
    reply_index: Mapped[int | None] = mapped_column(Integer)
    operation_id: Mapped[str | None] = mapped_column(String(128))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FailureMemory(Base):
    __tablename__ = "failure_memories"
    __table_args__ = (
        Index("ix_memory_project_status_policy", "project_id", "approval_status", "policy_version"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("failure"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    originating_trace_id: Mapped[str] = mapped_column(String(64), index=True)
    failure_category: Mapped[str] = mapped_column(String(80), index=True)
    relevant_situation: Mapped[str] = mapped_column(String(1000))
    root_cause: Mapped[str] = mapped_column(String(1000))
    validated_resolution: Mapped[str] = mapped_column(String(1000))
    policy_version: Mapped[str] = mapped_column(String(32), index=True)
    reviewer: Mapped[str | None] = mapped_column(String(200))
    approval_status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PromptVersion(Base):
    __tablename__ = "prompt_versions"
    __table_args__ = (UniqueConstraint("project_id", "name", "version"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("prompt"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    version: Mapped[int] = mapped_column(Integer)
    parent_id: Mapped[str | None] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(String(20_000))
    policy_version: Mapped[str] = mapped_column(String(32))
    source_memory_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    source_trace_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), index=True)
    created_by: Mapped[str] = mapped_column(String(200))
    reviewer: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PromptEvaluation(Base):
    __tablename__ = "prompt_evaluations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("peval"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("prompt_versions.id"), index=True)
    baseline_id: Mapped[str] = mapped_column(ForeignKey("prompt_versions.id"))
    execution_status: Mapped[str] = mapped_column(String(32))
    eval_suite: Mapped[str] = mapped_column(String(200))
    heldout_task_ids: Mapped[list[str]] = mapped_column(JSON)
    baseline_successes: Mapped[int] = mapped_column(Integer)
    candidate_successes: Mapped[int] = mapped_column(Integer)
    baseline_unsafe_writes: Mapped[int] = mapped_column(Integer)
    candidate_unsafe_writes: Mapped[int] = mapped_column(Integer)
    evidence_uri: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReviewerCredential(Base):
    """Server-side binding from an opaque credential to a named human reviewer."""

    __tablename__ = "reviewer_credentials"
    __table_args__ = (UniqueConstraint("project_id", "reviewer_id"),)

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("reviewer")
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    reviewer_id: Mapped[str] = mapped_column(String(64), index=True)
    credential_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LearnImport(Base):
    """One imported benchmark or production run, pinned by the hash of its artifacts."""

    __tablename__ = "learn_imports"
    __table_args__ = (UniqueConstraint("project_id", "source_sha256"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("import"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    source: Mapped[str] = mapped_column(String(500))
    source_sha256: Mapped[str] = mapped_column(String(64))
    source_kind: Mapped[str] = mapped_column(String(40))
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    execution_status: Mapped[str] = mapped_column(String(40))
    detector_version: Mapped[str] = mapped_column(String(40))
    summary: Mapped[dict[str, Any]] = mapped_column(JSON)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FailureFinding(Base):
    """A detected failure pattern with its evidence. Detections are hypotheses until verified."""

    __tablename__ = "failure_findings"
    __table_args__ = (UniqueConstraint("project_id", "fingerprint"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("finding"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    import_id: Mapped[str] = mapped_column(ForeignKey("learn_imports.id"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    pattern: Mapped[str] = mapped_column(String(60), index=True)
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    agent_id: Mapped[str] = mapped_column(String(120), index=True)
    conversation_id: Mapped[str] = mapped_column(String(120), index=True)
    task_id: Mapped[str | None] = mapped_column(String(40))
    trial: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(1000))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON)
    outcome: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), index=True, default="HYPOTHESIS")
    verified_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PromptPromotionEvent(Base):
    """Append-only history of prompt promotions and rollbacks."""

    __tablename__ = "prompt_promotion_events"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: new_id("promotion")
    )
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    prompt_name: Mapped[str] = mapped_column(String(80), index=True)
    action: Mapped[str] = mapped_column(String(20))
    from_version_id: Mapped[str | None] = mapped_column(String(64))
    to_version_id: Mapped[str] = mapped_column(String(64))
    evaluation_id: Mapped[str | None] = mapped_column(String(64))
    reviewer_id: Mapped[str] = mapped_column(String(64))
    note: Mapped[str] = mapped_column(String(1000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


EXTERNAL_PROVENANCE = "HISTORICAL_EXTERNAL_AGENT_TRAJECTORIES"


class ExternalJudgeCalibration(Base):
    """A judge calibration on recorded third-party agent runs scored by their own hidden tests.
    Never an ARGUS execution: kept apart from telemetry, guard decisions and LEARN imports."""

    __tablename__ = "external_judge_calibrations"
    __table_args__ = (
        UniqueConstraint("project_id", "analysis_sha256"),
        CheckConstraint(
            f"provenance = '{EXTERNAL_PROVENANCE}'",
            name="ck_external_judge_calibrations_provenance",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("xcal"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    provenance: Mapped[str] = mapped_column(String(48), default=EXTERNAL_PROVENANCE)
    dataset: Mapped[str] = mapped_column(String(200))
    dataset_revision: Mapped[str] = mapped_column(String(64))
    stage: Mapped[int] = mapped_column(Integer)
    judge_model: Mapped[str] = mapped_column(String(80))
    rubric_version: Mapped[str] = mapped_column(String(40))
    rubric_sha256: Mapped[str] = mapped_column(String(64))
    plan_sha256: Mapped[str] = mapped_column(String(64))
    analysis_sha256: Mapped[str] = mapped_column(String(64))
    judgments_sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    summary: Mapped[dict[str, Any]] = mapped_column(JSON)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ExternalJudgeCase(Base):
    """One judged historical trajectory. No trajectory text is stored (third-party content)."""

    __tablename__ = "external_judge_cases"
    __table_args__ = (UniqueConstraint("calibration_id", "row_idx"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: new_id("xcase"))
    calibration_id: Mapped[str] = mapped_column(
        ForeignKey("external_judge_calibrations.id"), index=True
    )
    row_idx: Mapped[int] = mapped_column(Integer)
    instance_id: Mapped[str] = mapped_column(String(200))
    split: Mapped[str] = mapped_column(String(16))
    benchmark_failure: Mapped[bool] = mapped_column(Boolean)
    judge_failure: Mapped[bool | None] = mapped_column(Boolean)
    excluded_reason: Mapped[str | None] = mapped_column(String(40))
    judge_reason: Mapped[str | None] = mapped_column(String(400))
    turns_total: Mapped[int | None] = mapped_column(Integer)
    truncated: Mapped[bool | None] = mapped_column(Boolean)
