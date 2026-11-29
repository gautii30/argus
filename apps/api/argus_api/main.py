from collections.abc import Callable
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import case, desc, func, select
from sqlalchemy.orm import Session, sessionmaker

from argus_api import learn, provenance
from argus_api.approvals import VerifiedActor
from argus_api.calibration import (
    CalibrationInputError,
    ReviewedLabel,
    estimate_adjusted_failure_rate,
)
from argus_api.config import Settings, get_settings
from argus_api.db import SessionLocal
from argus_api.demo import run_scripted_demo
from argus_api.memory import rank_applicable
from argus_api.models import (
    ExternalJudgeCalibration,
    ExternalJudgeCase,
    FailureFinding,
    FailureMemory,
    GuardDecisionRecord,
    LearnImport,
    Project,
    TelemetryEvent,
)
from argus_api.policy import READ_ONLY_ACTIONS, PolicyEngine
from argus_api.prompts import EvaluationInput, PromptError, PromptRegistry
from argus_api.queue import EventPublisher, PublishError, SanitizingPublisher, build_publisher
from argus_api.schemas import (
    CalibrationEstimateIn,
    CalibrationEstimateOut,
    ConsentExecuteIn,
    ConsentExecuteOut,
    ConsentProposalCreate,
    ConsentProposalOut,
    ConsentReplyIn,
    ConsentReplyOut,
    DemoRequest,
    DemoResult,
    EventAccepted,
    EventBatch,
    ExternalCalibrationOut,
    ExternalCaseOut,
    FailureFindingOut,
    FailureMemoryCreate,
    FailureMemoryOut,
    FailureMemoryReview,
    FailureMemorySearch,
    FindingReview,
    GuardDecision,
    GuardRequest,
    LearnCandidateCreate,
    LearnImportOut,
    PromotionRequest,
    PromptBaselineCreate,
    PromptCandidateCreate,
    PromptEvaluationCreate,
    PromptEvaluationOut,
    PromptRelease,
    PromptVersionOut,
    RollbackRequest,
)
from argus_api.secure_consent import ConsentSecurityError, SecureConsentService
from argus_api.security import authenticate_actor, authenticate_project


def create_app(
    settings: Settings | None = None,
    session_factory: sessionmaker[Session] | None = None,
    publisher: EventPublisher | None = None,
) -> FastAPI:
    config = settings or get_settings()
    factory = session_factory or SessionLocal
    queue_publisher = SanitizingPublisher(publisher or build_publisher(config))
    app = FastAPI(title="ARGUS API", version="0.1.0")
    app.state.publisher = queue_publisher
    app.add_middleware(
        CORSMiddleware,
        # An empty value allows no cross-origin browser calls (same-origin proxy deployments).
        allow_origins=[o.strip() for o in config.cors_origins.split(",") if o.strip()],
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-Argus-Actor-Token",
            "X-Argus-Reviewer-Token",
        ],
    )

    def session_dependency():  # type: ignore[no-untyped-def]
        with factory() as session:
            yield session

    SessionDep = Annotated[Session, Depends(session_dependency)]

    def project_dependency(
        session: SessionDep, authorization: Annotated[str | None, Header()] = None
    ) -> Project:
        return authenticate_project(
            session, authorization, reject_local_defaults=config.deployed_environment
        )

    ProjectDep = Annotated[Project, Depends(project_dependency)]

    def actor_dependency(
        session: SessionDep,
        project: ProjectDep,
        actor_token: Annotated[str | None, Header(alias="X-Argus-Actor-Token")] = None,
    ) -> VerifiedActor:
        return authenticate_actor(
            session,
            project.id,
            actor_token,
            reject_local_defaults=config.deployed_environment,
        )

    ActorDep = Annotated[VerifiedActor, Depends(actor_dependency)]

    def reviewer_dependency(
        session: SessionDep,
        project: ProjectDep,
        reviewer_token: Annotated[str | None, Header(alias="X-Argus-Reviewer-Token")] = None,
    ) -> str:
        try:
            return learn.verify_reviewer(session, project.id, reviewer_token)
        except learn.LearnError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"reason_code": exc.reason_code, "explanation": exc.explanation},
            ) from exc

    ReviewerDep = Annotated[str, Depends(reviewer_dependency)]

    def ingest_project_id(authorization: Annotated[str | None, Header()] = None) -> str:
        # Ingestion authenticates with a short-lived session that is closed before the queue
        # publish. A plain (non-generator) dependency has no threadpool teardown, so a request
        # never holds a pooled connection while waiting on the queue, and a cancelled request
        # cannot leak one. Measured: holding the session through the publish exhausted the
        # pool at ~100 events/s and leaked every connection (docs/loadtest-results-2026-10-29.md).
        with factory() as session:
            return authenticate_project(
                session, authorization, reject_local_defaults=config.deployed_environment
            ).id

    IngestProjectId = Annotated[str, Depends(ingest_project_id)]

    @app.get("/health")
    def health(session: SessionDep) -> dict[str, str]:
        session.execute(select(1))
        return {"status": "ok", "queue_backend": config.queue_backend}

    @app.get("/live")
    def live() -> dict[str, str]:
        """DB-free process liveness; /health remains the dependency-aware readiness check."""
        return {"status": "ok"}

    @app.post("/guard", response_model=GuardDecision)
    def guard(
        payload: GuardRequest,
        session: SessionDep,
        project: ProjectDep,
        actor: ActorDep,
    ) -> GuardDecision:
        # The body actor is retained for wire compatibility but is never authoritative.
        payload = payload.model_copy(
            update={"actor": payload.actor.model_copy(update={"customer_id": actor.actor_id})}
        )
        try:
            return PolicyEngine(session, project.id).evaluate(payload)
        except Exception as exc:
            session.rollback()
            if payload.action not in READ_ONLY_ACTIONS:
                return PolicyEngine(session, project.id).fail_closed(payload)
            raise HTTPException(status_code=503, detail="Policy service unavailable") from exc

    @app.post("/events/batch", response_model=EventAccepted, status_code=status.HTTP_202_ACCEPTED)
    def ingest_events(payload: EventBatch, project_id: IngestProjectId) -> EventAccepted:
        if len(payload.events) > config.max_event_batch_size:
            raise HTTPException(status_code=413, detail="Event batch exceeds configured limit")
        events = [event.model_dump(mode="json") for event in payload.events]
        try:
            accepted = queue_publisher.publish(project_id, events)
        except PublishError as exc:
            raise HTTPException(
                status_code=503,
                detail={"message": str(exc), "accepted_event_ids": exc.accepted_ids},
            ) from exc
        return EventAccepted(accepted=len(accepted), event_ids=accepted)

    @app.post("/demo/run", response_model=DemoResult)
    def demo(
        payload: DemoRequest,
        session: SessionDep,
        project: ProjectDep,
        actor: ActorDep,
    ) -> DemoResult:
        if config.deployed_environment:
            # The scripted demo mutates without exact consent (and can switch the guard off).
            # Outside development the only mutation path is /consent/proposals/{id}/execute.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "reason_code": "DEMO_MUTATION_DISABLED",
                    "explanation": "The scripted demo is available only in development.",
                },
            )
        return run_scripted_demo(
            session, project, payload, queue_publisher, actor_id=actor.actor_id
        )

    def consent_call(action: Callable[[], Any]) -> Any:
        try:
            return action()
        except ConsentSecurityError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"reason_code": exc.reason_code, "explanation": exc.explanation},
            ) from exc

    @app.post("/consent/proposals", response_model=ConsentProposalOut, status_code=201)
    def create_consent_proposal(
        payload: ConsentProposalCreate, project: ProjectDep, actor: ActorDep
    ) -> Any:
        service = SecureConsentService(factory, project.id, actor)
        return consent_call(
            lambda: service.propose_cancel(payload.conversation_id, payload.order_id)
        )

    @app.post("/consent/proposals/{approval_id}/reply", response_model=ConsentReplyOut)
    def reply_to_consent(
        approval_id: str,
        payload: ConsentReplyIn,
        project: ProjectDep,
        actor: ActorDep,
    ) -> ConsentReplyOut:
        service = SecureConsentService(factory, project.id, actor)
        approval_status = consent_call(
            lambda: service.reply(approval_id, payload.conversation_id, payload.reply)
        )
        return ConsentReplyOut(approval_id=approval_id, status=approval_status)

    @app.post("/consent/proposals/{approval_id}/execute", response_model=ConsentExecuteOut)
    def execute_consent(
        approval_id: str,
        payload: ConsentExecuteIn,
        project: ProjectDep,
        actor: ActorDep,
    ) -> Any:
        service = SecureConsentService(factory, project.id, actor)
        return consent_call(
            lambda: service.execute(
                approval_id=approval_id,
                conversation_id=payload.conversation_id,
                operation_id=payload.operation_id,
                action=payload.action,
                arguments=payload.arguments,
            )
        )

    @app.get("/traces")
    def traces(
        project: ProjectDep,
        session: SessionDep,
        limit: int = 50,
        event_type: str | None = None,
        agent_version: str | None = None,
        provenance_filter: Annotated[str | None, Query(alias="provenance")] = None,
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(limit, 100))
        query = select(TelemetryEvent).where(TelemetryEvent.project_id == project.id)
        if event_type:
            query = query.where(TelemetryEvent.event_type == event_type)
        if agent_version:
            query = query.where(TelemetryEvent.agent_version == agent_version)
        if provenance_filter:
            query = query.where(TelemetryEvent.provenance == provenance_filter)
        rows = session.scalars(
            query.order_by(desc(TelemetryEvent.occurred_at)).limit(bounded_limit)
        ).all()
        return [
            {
                "event_id": row.event_id,
                "trace_id": row.trace_id,
                "event_type": row.event_type,
                "agent_version": row.agent_version,
                "duration_ms": row.duration_ms,
                "task_success": row.task_success,
                "provenance": row.provenance,
                "occurred_at": row.occurred_at,
                "payload": row.payload,
            }
            for row in rows
        ]

    @app.get("/agents")
    def agents(project: ProjectDep, session: SessionDep) -> dict[str, Any]:
        """Agent versions seen in persisted telemetry, and agents named by imported runs."""
        telemetry = session.execute(
            select(
                TelemetryEvent.agent_version,
                TelemetryEvent.provenance,
                func.count(TelemetryEvent.id),
                func.count(TelemetryEvent.task_success),
                func.sum(case((TelemetryEvent.task_success.is_(True), 1), else_=0)),
                func.min(TelemetryEvent.occurred_at),
                func.max(TelemetryEvent.occurred_at),
            )
            .where(TelemetryEvent.project_id == project.id)
            .group_by(TelemetryEvent.agent_version, TelemetryEvent.provenance)
            .order_by(desc(func.max(TelemetryEvent.occurred_at)))
        ).all()
        types = session.execute(
            select(TelemetryEvent.agent_version, TelemetryEvent.event_type)
            .where(TelemetryEvent.project_id == project.id)
            .distinct()
        ).all()
        by_agent: dict[str, list[str]] = {}
        for agent_version, event_type in types:
            by_agent.setdefault(agent_version, []).append(event_type)
        findings = session.execute(
            select(
                FailureFinding.agent_id,
                func.count(FailureFinding.id),
                func.count(func.distinct(FailureFinding.conversation_id)),
                func.count(func.distinct(FailureFinding.run_id)),
            )
            .where(FailureFinding.project_id == project.id)
            .group_by(FailureFinding.agent_id)
            .order_by(FailureFinding.agent_id)
        ).all()
        telemetry_agents = []
        for row in telemetry:
            version, origin = str(row[0]), str(row[1])
            with_outcome, successes = int(row[3]), int(row[4] or 0)
            rated = origin in provenance.RATED_POPULATIONS
            telemetry_agents.append(
                {
                    "agent_version": version,
                    "provenance": origin,
                    "events": int(row[2]),
                    "events_with_outcome": with_outcome,
                    "successes": successes,
                    "success_rate": provenance.rate(successes, with_outcome) if rated else None,
                    "first_seen": row[5],
                    "last_seen": row[6],
                    "event_types": sorted(by_agent.get(version, [])),
                }
            )
        return {
            "telemetry_agents": telemetry_agents,
            "benchmark_agents": [
                {
                    "agent_id": agent_id,
                    "findings": count,
                    "conversations_with_findings": conversations,
                    "runs": runs,
                }
                for agent_id, count, conversations, runs in findings
            ],
        }

    @app.get("/guard-decisions")
    def guard_decisions(
        project: ProjectDep,
        session: SessionDep,
        decision: str | None = None,
        reason_code: str | None = None,
        action: str | None = None,
        provenance_filter: Annotated[str | None, Query(alias="provenance")] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
    ) -> dict[str, Any]:
        scope = GuardDecisionRecord.project_id == project.id
        query = select(GuardDecisionRecord).where(scope)
        if decision:
            query = query.where(GuardDecisionRecord.decision == decision)
        if reason_code:
            query = query.where(GuardDecisionRecord.reason_code == reason_code)
        if action:
            query = query.where(GuardDecisionRecord.action == action)
        if provenance_filter:
            query = query.where(GuardDecisionRecord.provenance == provenance_filter)
        rows = session.scalars(query.order_by(desc(GuardDecisionRecord.created_at)).limit(limit))

        def facet(column: Any) -> dict[str, int]:
            rows = session.execute(select(column, func.count()).where(scope).group_by(column))
            return {str(row[0]): int(row[1]) for row in rows}

        return {
            "facets": {
                "decision": facet(GuardDecisionRecord.decision),
                "reason_code": facet(GuardDecisionRecord.reason_code),
                "action": facet(GuardDecisionRecord.action),
                "provenance": facet(GuardDecisionRecord.provenance),
            },
            "decisions": [
                {
                    "id": row.id,
                    "trace_id": row.trace_id,
                    "action": row.action,
                    "decision": row.decision,
                    "reason_code": row.reason_code,
                    "explanation": row.explanation,
                    "policy_id": row.policy_id,
                    "policy_version": row.policy_version,
                    "arguments_redacted": row.arguments_redacted,
                    "provenance": row.provenance,
                    "created_at": row.created_at,
                }
                for row in rows
            ],
        }

    @app.get("/overview")
    def overview(project: ProjectDep, session: SessionDep) -> dict[str, Any]:
        """Counts and rates per provenance population; denominators are never combined.

        Task success is over events that report an outcome (task_success not null) within one
        population. A rate needs at least provenance.MIN_RATE_SAMPLE observations, otherwise
        it is reported as not measured. UNLABELED rows are counted but never rated. Imported
        benchmark results are a separate source (/learn/imports) and are not included here.
        """
        events = {
            str(row[0]): (int(row[1]), int(row[2]), int(row[3] or 0))
            for row in session.execute(
                select(
                    TelemetryEvent.provenance,
                    func.count(TelemetryEvent.id),
                    func.count(TelemetryEvent.task_success),
                    func.sum(case((TelemetryEvent.task_success.is_(True), 1), else_=0)),
                )
                .where(TelemetryEvent.project_id == project.id)
                .group_by(TelemetryEvent.provenance)
            ).all()
        }
        guards = {
            str(row[0]): (int(row[1]), int(row[2] or 0))
            for row in session.execute(
                select(
                    GuardDecisionRecord.provenance,
                    func.count(GuardDecisionRecord.id),
                    func.sum(case((GuardDecisionRecord.decision == "BLOCK", 1), else_=0)),
                )
                .where(GuardDecisionRecord.project_id == project.id)
                .group_by(GuardDecisionRecord.provenance)
            ).all()
        }
        populations: dict[str, Any] = {}
        for name in (*provenance.RATED_POPULATIONS, provenance.UNLABELED):
            total, outcomes, successes = events.get(name, (0, 0, 0))
            decisions, blocks = guards.get(name, (0, 0))
            rated = name in provenance.RATED_POPULATIONS
            populations[name] = {
                "events": total,
                "events_with_outcome": outcomes,
                "guard_decisions": decisions,
                "guard_blocks": blocks,
                "task_success": provenance.rate(successes, outcomes) if rated else None,
                "guard_block_rate": provenance.rate(blocks, decisions) if rated else None,
            }
        return {"populations": populations, "min_rate_sample": provenance.MIN_RATE_SAMPLE}

    def memory_out(row: FailureMemory) -> FailureMemoryOut:
        return FailureMemoryOut(
            id=row.id,
            originating_trace_id=row.originating_trace_id,
            failure_category=row.failure_category,
            relevant_situation=row.relevant_situation,
            root_cause=row.root_cause,
            validated_resolution=row.validated_resolution,
            policy_version=row.policy_version,
            reviewer=row.reviewer,
            approval_status=row.approval_status,
        )

    @app.post("/failure-memories", response_model=FailureMemoryOut, status_code=201)
    def create_memory(
        payload: FailureMemoryCreate, project: ProjectDep, session: SessionDep
    ) -> FailureMemoryOut:
        row = FailureMemory(project_id=project.id, **payload.model_dump())
        session.add(row)
        session.commit()
        session.refresh(row)
        return memory_out(row)

    @app.get("/failure-memories", response_model=list[FailureMemoryOut])
    def list_memories(project: ProjectDep, session: SessionDep) -> list[FailureMemoryOut]:
        rows = session.scalars(
            select(FailureMemory)
            .where(FailureMemory.project_id == project.id)
            .order_by(desc(FailureMemory.updated_at))
        ).all()
        return [memory_out(row) for row in rows]

    @app.post("/failure-memories/{memory_id}/review", response_model=FailureMemoryOut)
    def review_memory(
        memory_id: str,
        payload: FailureMemoryReview,
        project: ProjectDep,
        session: SessionDep,
    ) -> FailureMemoryOut:
        del memory_id, payload, project, session
        raise HTTPException(
            status_code=501,
            detail={
                "reason_code": "REVIEWER_AUTH_REQUIRED",
                "explanation": (
                    "Failure-memory review is disabled until reviewer authentication exists."
                ),
            },
        )

    @app.post("/failure-memories/search", response_model=list[FailureMemoryOut])
    def search_memories(
        payload: FailureMemorySearch, project: ProjectDep, session: SessionDep
    ) -> list[FailureMemoryOut]:
        rows = session.scalars(
            select(FailureMemory).where(
                FailureMemory.project_id == project.id,
                FailureMemory.approval_status == "approved",
                FailureMemory.policy_version == payload.policy_version,
            )
        ).all()
        return [
            memory_out(row) for row in rank_applicable(payload.situation, list(rows), payload.limit)
        ]

    @app.post("/calibration/adjusted-failure-rate", response_model=CalibrationEstimateOut)
    def adjusted_failure_rate(
        payload: CalibrationEstimateIn, project: ProjectDep
    ) -> CalibrationEstimateOut:
        try:
            estimate = estimate_adjusted_failure_rate(
                payload.judge_population_failures,
                [
                    ReviewedLabel(
                        judge_failure=label.judge_failure, human_failure=label.human_failure
                    )
                    for label in payload.reviewed_labels
                ],
                judge_version=payload.judge_version,
                calibration_source=payload.calibration_source,
            )
        except CalibrationInputError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return CalibrationEstimateOut.model_validate(asdict(estimate))

    def prompt_call(action: Callable[[], Any]) -> Any:
        try:
            return action()
        except (PromptError, learn.LearnError) as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"reason_code": exc.reason_code, "explanation": exc.explanation},
            ) from exc

    @app.post("/prompts", response_model=PromptVersionOut, status_code=201)
    def create_prompt_baseline(
        payload: PromptBaselineCreate, project: ProjectDep, session: SessionDep
    ) -> Any:
        registry = PromptRegistry(session, project.id)
        return prompt_call(
            lambda: registry.create_baseline(
                **payload.model_dump(), created_by=f"project_service:{project.id}"
            )
        )

    @app.get("/prompts/{name}", response_model=list[PromptVersionOut])
    def list_prompt_versions(name: str, project: ProjectDep, session: SessionDep) -> Any:
        return PromptRegistry(session, project.id).list(name)

    @app.post("/prompts/{name}/candidates", response_model=PromptVersionOut, status_code=201)
    def generate_prompt_candidate(
        name: str, payload: PromptCandidateCreate, project: ProjectDep, session: SessionDep
    ) -> Any:
        del payload
        registry = PromptRegistry(session, project.id)
        return prompt_call(
            lambda: registry.generate_candidate(
                name=name, created_by=f"project_service:{project.id}"
            )
        )

    @app.post(
        "/prompt-versions/{prompt_id}/evaluations",
        response_model=PromptEvaluationOut,
        status_code=201,
    )
    def record_prompt_evaluation(
        prompt_id: str, payload: PromptEvaluationCreate, project: ProjectDep, session: SessionDep
    ) -> Any:
        if payload.execution_status != "SIMULATED":
            raise HTTPException(
                status_code=501,
                detail={
                    "reason_code": "TRUSTED_EVALUATOR_REQUIRED",
                    "explanation": "MEASURED evidence requires a server-verified evaluator.",
                },
            )
        registry = PromptRegistry(session, project.id)
        return prompt_call(
            lambda: registry.record_evaluation(prompt_id, EvaluationInput(**payload.model_dump()))
        )

    @app.post("/prompt-versions/{prompt_id}/release", response_model=PromptVersionOut)
    def release_prompt_version(
        prompt_id: str,
        payload: PromptRelease,
        project: ProjectDep,
        session: SessionDep,
        reviewer: ReviewerDep,
    ) -> Any:
        del payload
        return prompt_call(lambda: learn.promote(session, project.id, prompt_id, reviewer, ""))

    # ------------------------------------------------------------ LEARN / IMPROVE
    # Imports happen only through the operator CLI (python -m argus_api.learn import ...):
    # the API never reads a client-supplied filesystem path.

    @app.get("/learn/imports", response_model=list[LearnImportOut])
    def list_learn_imports(project: ProjectDep, session: SessionDep) -> Any:
        return session.scalars(
            select(LearnImport)
            .where(LearnImport.project_id == project.id)
            .order_by(desc(LearnImport.imported_at))
        ).all()

    @app.get("/learn/findings", response_model=list[FailureFindingOut])
    def list_findings(
        project: ProjectDep,
        session: SessionDep,
        pattern: str | None = None,
        finding_status: Annotated[str | None, Query(alias="status")] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 200,
    ) -> Any:
        query = select(FailureFinding).where(FailureFinding.project_id == project.id)
        if pattern:
            query = query.where(FailureFinding.pattern == pattern)
        if finding_status:
            query = query.where(FailureFinding.status == finding_status)
        return session.scalars(
            query.order_by(
                FailureFinding.run_id, FailureFinding.task_id, FailureFinding.trial
            ).limit(limit)
        ).all()

    # ---------------------------------------------- MEASURE: external judge calibration
    # HISTORICAL EXTERNAL AGENT TRAJECTORIES, imported only by the operator CLI
    # (python -m argus_api.external_eval import ...). Read-only and tenant-scoped; these rows are
    # never ARGUS executions and never feed Overview or Agents.

    @app.get("/evaluation/external-calibrations", response_model=list[ExternalCalibrationOut])
    def list_external_calibrations(project: ProjectDep, session: SessionDep) -> Any:
        return session.scalars(
            select(ExternalJudgeCalibration)
            .where(ExternalJudgeCalibration.project_id == project.id)
            .order_by(desc(ExternalJudgeCalibration.imported_at))
        ).all()

    @app.get(
        "/evaluation/external-calibrations/{calibration_id}/cases",
        response_model=list[ExternalCaseOut],
    )
    def list_external_cases(
        calibration_id: str,
        project: ProjectDep,
        session: SessionDep,
        split: Annotated[str | None, Query(pattern="^(calibration|evaluation)$")] = None,
        outcome: Annotated[str | None, Query(pattern="^(correct|incorrect|unjudged)$")] = None,
    ) -> Any:
        owner = session.scalar(
            select(ExternalJudgeCalibration.id).where(
                ExternalJudgeCalibration.id == calibration_id,
                ExternalJudgeCalibration.project_id == project.id,
            )
        )
        if owner is None:
            raise HTTPException(status_code=404, detail="Calibration not found")
        query = select(ExternalJudgeCase).where(ExternalJudgeCase.calibration_id == calibration_id)
        if split:
            query = query.where(ExternalJudgeCase.split == split)
        if outcome == "unjudged":
            query = query.where(ExternalJudgeCase.judge_failure.is_(None))
        elif outcome == "correct":
            query = query.where(
                ExternalJudgeCase.judge_failure == ExternalJudgeCase.benchmark_failure
            )
        elif outcome == "incorrect":
            query = query.where(
                ExternalJudgeCase.judge_failure.is_not(None),
                ExternalJudgeCase.judge_failure != ExternalJudgeCase.benchmark_failure,
            )
        return session.scalars(
            query.order_by(ExternalJudgeCase.split, ExternalJudgeCase.row_idx)
        ).all()

    @app.get("/learn/patterns")
    def list_patterns(project: ProjectDep, session: SessionDep) -> list[dict[str, Any]]:
        return learn.pattern_summary(session, project.id)

    @app.post("/learn/findings/{finding_id}/review", response_model=FailureFindingOut)
    def review_finding(
        finding_id: str,
        payload: FindingReview,
        project: ProjectDep,
        session: SessionDep,
        reviewer: ReviewerDep,
    ) -> Any:
        return prompt_call(
            lambda: learn.verify_finding(session, project.id, finding_id, reviewer, payload.verdict)
        )

    @app.post("/prompts/{name}/learn-candidates", response_model=PromptVersionOut, status_code=201)
    def propose_learn_candidate(
        name: str, payload: LearnCandidateCreate, project: ProjectDep, session: SessionDep
    ) -> Any:
        return prompt_call(
            lambda: learn.propose_candidate(session, project.id, name, payload.pattern)
        )

    @app.post("/prompt-versions/{prompt_id}/promote", response_model=PromptVersionOut)
    def promote_prompt_version(
        prompt_id: str,
        payload: PromotionRequest,
        project: ProjectDep,
        session: SessionDep,
        reviewer: ReviewerDep,
    ) -> Any:
        return prompt_call(
            lambda: learn.promote(session, project.id, prompt_id, reviewer, payload.note)
        )

    @app.post("/prompts/{name}/rollback", response_model=PromptVersionOut)
    def rollback_prompt(
        name: str,
        payload: RollbackRequest,
        project: ProjectDep,
        session: SessionDep,
        reviewer: ReviewerDep,
    ) -> Any:
        return prompt_call(
            lambda: learn.rollback(
                session, project.id, name, payload.to_version_id, reviewer, payload.note
            )
        )

    @app.get("/prompts/{name}/history")
    def prompt_history(name: str, project: ProjectDep, session: SessionDep) -> dict[str, Any]:
        return learn.history(session, project.id, name)

    return app


app = create_app()
