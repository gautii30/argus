from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from argus_api.models import ConsentApproval, utcnow

ReplyClass = Literal["AFFIRM", "DENY", "UNCLEAR"]


@dataclass(frozen=True)
class VerifiedActor:
    """Identity established by a server-side credential or trusted authentication tool."""

    project_id: str
    actor_id: str
    source: str


@dataclass(frozen=True)
class ClaimResult:
    claimed: bool
    reason_code: str
    approval_id: str
    operation_id: str | None


class ApprovalRepository:
    """Database-backed approval lifecycle with atomic conditional state transitions."""

    def __init__(self, session_factory: sessionmaker[Session], project_id: str) -> None:
        self.session_factory = session_factory
        self.project_id = project_id

    def create(
        self,
        *,
        approval_id: str,
        actor: VerifiedActor,
        conversation_id: str,
        action: str,
        arguments: dict[str, object],
        canonical_action: str,
        confirmation_fingerprint: str,
        shown_from_index: int,
        ttl_seconds: int = 300,
        initial_status: str = "pending",
        reply_class: ReplyClass | None = None,
        reply_index: int | None = None,
    ) -> ConsentApproval:
        if actor.project_id != self.project_id:
            raise ValueError("Verified actor belongs to a different project")
        now = utcnow()
        with self.session_factory() as session:
            row = ConsentApproval(
                id=approval_id,
                project_id=self.project_id,
                conversation_id=conversation_id,
                actor_id=actor.actor_id,
                actor_source=actor.source,
                action=action,
                arguments_json=arguments,
                canonical_action=canonical_action,
                confirmation_fingerprint=confirmation_fingerprint,
                shown_from_index=shown_from_index,
                status=initial_status,
                reply_class=reply_class,
                reply_index=reply_index,
                expires_at=now + timedelta(seconds=ttl_seconds),
                updated_at=now,
            )
            session.add(row)
            try:
                # Insert first. If another request created this deterministic approval id,
                # rolling back must not supersede the winner.
                session.flush()
                session.execute(
                    update(ConsentApproval)
                    .where(
                        ConsentApproval.project_id == self.project_id,
                        ConsentApproval.conversation_id == conversation_id,
                        ConsentApproval.actor_id == actor.actor_id,
                        ConsentApproval.canonical_action == canonical_action,
                        ConsentApproval.id != approval_id,
                        ConsentApproval.status.in_(("pending", "approved", "unclear")),
                    )
                    .values(status="superseded", updated_at=now)
                )
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = session.get(ConsentApproval, approval_id)
                if existing is None:
                    raise
                return existing
            session.refresh(row)
            return row

    def get(self, approval_id: str) -> ConsentApproval | None:
        with self.session_factory() as session:
            return session.scalar(
                select(ConsentApproval).where(
                    ConsentApproval.id == approval_id,
                    ConsentApproval.project_id == self.project_id,
                )
            )

    def latest(self, conversation_id: str, canonical_action: str) -> ConsentApproval | None:
        with self.session_factory() as session:
            return session.scalar(
                select(ConsentApproval)
                .where(
                    ConsentApproval.project_id == self.project_id,
                    ConsentApproval.conversation_id == conversation_id,
                    ConsentApproval.canonical_action == canonical_action,
                )
                .order_by(ConsentApproval.created_at.desc(), ConsentApproval.id.desc())
            )

    def pending(self, conversation_id: str) -> list[ConsentApproval]:
        with self.session_factory() as session:
            return list(
                session.scalars(
                    select(ConsentApproval)
                    .where(
                        ConsentApproval.project_id == self.project_id,
                        ConsentApproval.conversation_id == conversation_id,
                        ConsentApproval.status == "pending",
                    )
                    .order_by(ConsentApproval.created_at, ConsentApproval.id)
                )
            )

    def all(self, conversation_id: str) -> list[ConsentApproval]:
        with self.session_factory() as session:
            return list(
                session.scalars(
                    select(ConsentApproval)
                    .where(
                        ConsentApproval.project_id == self.project_id,
                        ConsentApproval.conversation_id == conversation_id,
                    )
                    .order_by(ConsentApproval.created_at, ConsentApproval.id)
                )
            )

    def record_reply(
        self,
        approval_id: str,
        reply_class: ReplyClass,
        reply_index: int,
        *,
        actor_id: str,
        conversation_id: str,
        allow_revocation: bool = False,
    ) -> ConsentApproval | None:
        status = {"AFFIRM": "approved", "DENY": "denied", "UNCLEAR": "unclear"}[reply_class]
        # A first reply settles a pending approval. A later denial revokes an approval that has
        # not been executed yet (execution locks the row, so revocation and execution serialize).
        # Nothing re-approves after a denial or an unclear reply: the agent must propose again.
        # Opt-in so the frozen Tau2 consent versions keep their measured behaviour.
        revocable = allow_revocation and reply_class == "DENY"
        allowed_from = ("pending", "approved", "unclear") if revocable else ("pending",)
        now = utcnow()
        with self.session_factory() as session:
            session.execute(
                update(ConsentApproval)
                .where(
                    ConsentApproval.id == approval_id,
                    ConsentApproval.project_id == self.project_id,
                    ConsentApproval.actor_id == actor_id,
                    ConsentApproval.conversation_id == conversation_id,
                    ConsentApproval.status.in_(allowed_from),
                    ConsentApproval.expires_at > now,
                )
                .values(
                    status=status,
                    reply_class=reply_class,
                    reply_index=reply_index,
                    updated_at=now,
                )
            )
            session.commit()
            return session.get(ConsentApproval, approval_id)

    def claim(
        self,
        approval_id: str,
        operation_id: str,
        *,
        actor_id: str,
        conversation_id: str,
        canonical_action: str,
    ) -> ClaimResult:
        """Atomically reserve one approved operation.

        A repeated claim with the same operation id is reported as a replay rather than a new
        authorization. Callers with an idempotent backend may resume it deliberately; the Tau2
        adapter blocks the replay because the official tools do not accept idempotency keys.
        """
        now = utcnow()
        with self.session_factory() as session:
            result = session.execute(
                update(ConsentApproval)
                .where(
                    ConsentApproval.id == approval_id,
                    ConsentApproval.project_id == self.project_id,
                    ConsentApproval.actor_id == actor_id,
                    ConsentApproval.conversation_id == conversation_id,
                    ConsentApproval.canonical_action == canonical_action,
                    ConsentApproval.status == "approved",
                    ConsentApproval.expires_at > now,
                    ConsentApproval.operation_id.is_(None),
                )
                .values(
                    status="claimed",
                    operation_id=operation_id,
                    claimed_at=now,
                    updated_at=now,
                )
            )
            if cast(int, getattr(result, "rowcount", 0)) == 1:
                session.commit()
                return ClaimResult(True, "APPROVAL_CLAIMED", approval_id, operation_id)
            session.rollback()
            row = session.get(ConsentApproval, approval_id)
            if row is None or row.project_id != self.project_id:
                return ClaimResult(False, "APPROVAL_NOT_FOUND", approval_id, None)
            if row.actor_id != actor_id:
                return ClaimResult(False, "APPROVAL_ACTOR_MISMATCH", approval_id, None)
            if row.conversation_id != conversation_id:
                return ClaimResult(False, "APPROVAL_CONVERSATION_MISMATCH", approval_id, None)
            if row.canonical_action != canonical_action:
                return ClaimResult(False, "APPROVAL_ARGUMENT_MISMATCH", approval_id, None)
            expires_at = row.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if row.status in {"pending", "approved", "unclear"} and expires_at <= now:
                row.status = "expired"
                row.updated_at = now
                session.commit()
                return ClaimResult(False, "APPROVAL_EXPIRED", approval_id, row.operation_id)
            if row.status == "claimed" and row.operation_id == operation_id:
                return ClaimResult(False, "APPROVAL_CLAIM_REPLAY", approval_id, operation_id)
            codes = {
                "claimed": "APPROVAL_ALREADY_CLAIMED",
                "consumed": "APPROVAL_ALREADY_CONSUMED",
                "denied": "CONSENT_DECLINED",
                "unclear": "CONFIRMATION_REQUIRED",
                "superseded": "APPROVAL_SUPERSEDED",
                "expired": "APPROVAL_EXPIRED",
            }
            return ClaimResult(
                False, codes.get(row.status, "APPROVAL_NOT_READY"), approval_id, row.operation_id
            )

    def consume(self, approval_id: str, operation_id: str | None = None) -> bool:
        now = utcnow()
        conditions = [
            ConsentApproval.id == approval_id,
            ConsentApproval.project_id == self.project_id,
            ConsentApproval.status == "claimed",
        ]
        if operation_id is not None:
            conditions.append(ConsentApproval.operation_id == operation_id)
        with self.session_factory() as session:
            result = session.execute(
                update(ConsentApproval)
                .where(*conditions)
                .values(status="consumed", consumed_at=now, updated_at=now)
            )
            session.commit()
            return cast(int, getattr(result, "rowcount", 0)) == 1

    def release_unexecuted_claim(self, approval_id: str, operation_id: str) -> bool:
        """Release only when the caller knows the tool was never submitted for execution."""
        now = utcnow()
        with self.session_factory() as session:
            result = session.execute(
                update(ConsentApproval)
                .where(
                    ConsentApproval.id == approval_id,
                    ConsentApproval.project_id == self.project_id,
                    ConsentApproval.status == "claimed",
                    ConsentApproval.operation_id == operation_id,
                )
                .values(
                    status="approved",
                    operation_id=None,
                    claimed_at=None,
                    updated_at=now,
                )
            )
            session.commit()
            return cast(int, getattr(result, "rowcount", 0)) == 1

    def mark_execution_failed(self, approval_id: str, operation_id: str) -> bool:
        """Fail closed after an attempted tool call whose side-effect outcome is uncertain."""
        now = datetime.now(UTC)
        with self.session_factory() as session:
            result = session.execute(
                update(ConsentApproval)
                .where(
                    ConsentApproval.id == approval_id,
                    ConsentApproval.project_id == self.project_id,
                    ConsentApproval.status == "claimed",
                    ConsentApproval.operation_id == operation_id,
                )
                .values(status="execution_unknown", updated_at=now)
            )
            session.commit()
            return cast(int, getattr(result, "rowcount", 0)) == 1
