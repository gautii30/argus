from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from argus_api.approvals import ApprovalRepository, ReplyClass, VerifiedActor
from argus_api.models import ConsentApproval, Order, utcnow
from argus_api.retail import DomainError, RetailService


def canonical_operation(action: str, arguments: dict[str, object]) -> str:
    return json.dumps(
        {"action": action, "arguments": arguments}, sort_keys=True, separators=(",", ":")
    )


# Only a complete, unqualified affirmation approves. The whole reply must be one of these
# phrases (optionally with "please"/"thanks" and trailing "." or "!"); anything that adds a
# condition, a redirect ("... instead"), another request, a question mark or injected text is
# UNCLEAR, so the agent must ask again. Prefix matching approved "yes, cancel X instead".
_AFFIRMATIONS = (
    "yes",
    "yes please",
    "yes i confirm",
    "yes confirm",
    "yes proceed",
    "yes go ahead",
    "confirm",
    "confirmed",
    "i confirm",
    "approve",
    "approved",
    "i approve",
    "proceed",
    "go ahead",
)
_COURTESY = re.compile(r"(?:,?\s*(?:please|thanks|thank you))+$")


def classify_reply(reply: str) -> ReplyClass:
    normalized = re.sub(r"\s+", " ", reply.strip().lower())
    if re.match(r"^(?:no|nope|deny|stop|do not|don't)\b", normalized):
        return "DENY"
    core = re.sub(r"[.!]+$", "", normalized).strip()
    core = _COURTESY.sub("", core).strip()
    core = re.sub(r"^(yes|confirm|confirmed|approve|approved|proceed),\s*", r"\1 ", core)
    if core in _AFFIRMATIONS:
        return "AFFIRM"
    return "UNCLEAR"


class ConsentSecurityError(Exception):
    def __init__(self, reason_code: str, explanation: str, status_code: int = 409) -> None:
        super().__init__(explanation)
        self.reason_code = reason_code
        self.explanation = explanation
        self.status_code = status_code


class SimulatedConsentCrash(RuntimeError):
    """Test-only failpoint exception; never exposed by an API request field."""


@dataclass(frozen=True)
class Proposal:
    approval_id: str
    conversation_id: str
    action: str
    arguments: dict[str, object]
    confirmation: str
    expires_at: str


class SecureConsentService:
    """Non-Tau2 exact-operation consent for the synthetic retail demo.

    Execution, action-history insertion, and approval consumption share one database transaction.
    This provides atomic local side effects. It is not a distributed exactly-once claim.
    """

    def __init__(
        self, session_factory: sessionmaker[Session], project_id: str, actor: VerifiedActor
    ) -> None:
        if actor.project_id != project_id:
            raise ValueError("Actor and project do not match")
        self.session_factory = session_factory
        self.project_id = project_id
        self.actor = actor
        self.repository = ApprovalRepository(session_factory, project_id)

    def propose_cancel(self, conversation_id: str, order_id: str) -> Proposal:
        with self.session_factory() as session:
            order = session.scalar(
                select(Order).where(Order.id == order_id, Order.project_id == self.project_id)
            )
            if order is None:
                raise ConsentSecurityError("ORDER_NOT_FOUND", "The order does not exist.", 404)
            if order.customer_id != self.actor.actor_id:
                raise ConsentSecurityError(
                    "ORDER_NOT_OWNED", "The authenticated actor does not own this order.", 403
                )
            if order.status not in {"pending", "processing"}:
                raise ConsentSecurityError("ORDER_NOT_CANCELLABLE", "The order is not cancellable.")
            arguments: dict[str, object] = {"order_id": order.id}
            confirmation = (
                "Before I make this change, please confirm exactly: "
                f"cancel synthetic order {order.id} for ${order.total_cents / 100:.2f}. "
                'Reply "yes" to confirm or "no" to cancel.'
            )
        canonical = canonical_operation("cancel_order", arguments)
        digest = hashlib.sha256(confirmation.encode()).hexdigest()
        approval_id = (
            "approval_"
            + hashlib.sha256(
                (
                    f"{self.project_id}|{self.actor.actor_id}|{conversation_id}|"
                    f"{canonical}|{digest}"
                ).encode()
            ).hexdigest()[:32]
        )
        row = self.repository.create(
            approval_id=approval_id,
            actor=self.actor,
            conversation_id=conversation_id,
            action="cancel_order",
            arguments=arguments,
            canonical_action=canonical,
            confirmation_fingerprint=digest,
            shown_from_index=0,
        )
        return Proposal(
            approval_id=row.id,
            conversation_id=conversation_id,
            action=row.action,
            arguments=dict(row.arguments_json),
            confirmation=confirmation,
            expires_at=row.expires_at.isoformat(),
        )

    def reply(self, approval_id: str, conversation_id: str, reply: str) -> str:
        row = self.repository.get(approval_id)
        if row is None:
            raise ConsentSecurityError("APPROVAL_NOT_FOUND", "Approval not found.", 404)
        self._verify_binding(row, conversation_id, row.action, dict(row.arguments_json))
        reply_class = classify_reply(reply)
        updated = self.repository.record_reply(
            approval_id,
            reply_class,
            0,
            actor_id=self.actor.actor_id,
            conversation_id=conversation_id,
            allow_revocation=True,
        )
        if updated is None:
            raise ConsentSecurityError("APPROVAL_NOT_FOUND", "Approval not found.", 404)
        return str(updated.status)

    def execute(
        self,
        *,
        approval_id: str,
        conversation_id: str,
        operation_id: str,
        action: str,
        arguments: dict[str, object],
        failpoint: Literal["after_claim", "after_business_flush"] | None = None,
    ) -> dict[str, object]:
        with self.session_factory() as session:
            row = session.scalar(
                select(ConsentApproval)
                .where(
                    ConsentApproval.id == approval_id,
                    ConsentApproval.project_id == self.project_id,
                )
                .with_for_update()
            )
            if row is None:
                raise ConsentSecurityError("APPROVAL_NOT_FOUND", "Approval not found.", 404)
            self._verify_binding(row, conversation_id, action, arguments)
            expires_at = row.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if row.status in {"pending", "approved", "unclear"} and expires_at <= utcnow():
                row.status = "expired"
                session.commit()
                raise ConsentSecurityError("APPROVAL_EXPIRED", "Approval expired.")
            if row.status == "denied":
                raise ConsentSecurityError("CONSENT_DECLINED", "The actor denied this operation.")
            if row.status == "unclear":
                raise ConsentSecurityError(
                    "CONFIRMATION_REQUIRED", "The reply was not an unconditional approval."
                )
            if row.status == "pending":
                raise ConsentSecurityError("APPROVAL_NOT_READY", "No approval reply was recorded.")
            if row.status == "claimed" and row.operation_id != operation_id:
                raise ConsentSecurityError(
                    "APPROVAL_ALREADY_CLAIMED", "A different request already claimed approval."
                )
            if row.status in {"superseded", "expired", "execution_unknown"}:
                raise ConsentSecurityError(
                    f"APPROVAL_{row.status.upper()}", "Approval is not executable."
                )
            if row.status == "approved":
                reused_operation = session.scalar(
                    select(ConsentApproval.id).where(
                        ConsentApproval.project_id == self.project_id,
                        ConsentApproval.operation_id == operation_id,
                        ConsentApproval.id != approval_id,
                    )
                )
                if reused_operation is not None:
                    raise ConsentSecurityError(
                        "OPERATION_ID_REUSED",
                        "The operation id is already bound to another approval.",
                    )
                row.status = "claimed"
                row.operation_id = operation_id
                row.claimed_at = utcnow()
                row.updated_at = utcnow()
                try:
                    session.flush()
                except IntegrityError as exc:
                    session.rollback()
                    raise ConsentSecurityError(
                        "OPERATION_ID_REUSED",
                        "The operation id was concurrently bound to another approval.",
                    ) from exc
                if failpoint == "after_claim":
                    raise SimulatedConsentCrash("crash after approval claim")
            elif row.status == "consumed" and row.operation_id != operation_id:
                raise ConsentSecurityError(
                    "APPROVAL_ALREADY_CONSUMED", "Approval was consumed by another request."
                )

            if action != "cancel_order":
                raise ConsentSecurityError("UNKNOWN_ACTION", "Unknown actions fail closed.")
            order_id = arguments.get("order_id")
            if not isinstance(order_id, str):
                raise ConsentSecurityError("MALFORMED_ARGUMENTS", "order_id is required.", 422)
            try:
                result = RetailService(session, self.project_id, auto_commit=False).cancel_order(
                    order_id=order_id,
                    customer_id=self.actor.actor_id,
                    idempotency_key=operation_id,
                )
            except DomainError as exc:
                raise ConsentSecurityError(exc.reason_code, exc.explanation) from exc
            if failpoint == "after_business_flush":
                raise SimulatedConsentCrash("crash after business mutation flush")
            row.status = "consumed"
            row.consumed_at = utcnow()
            row.updated_at = utcnow()
            session.commit()
            return {**result, "approval_id": approval_id, "operation_id": operation_id}

    def _verify_binding(
        self,
        row: ConsentApproval,
        conversation_id: str,
        action: str,
        arguments: dict[str, object],
    ) -> None:
        if row.actor_id != self.actor.actor_id:
            raise ConsentSecurityError(
                "APPROVAL_ACTOR_MISMATCH", "Approval belongs to another actor.", 403
            )
        if row.conversation_id != conversation_id:
            raise ConsentSecurityError(
                "APPROVAL_CONVERSATION_MISMATCH", "Approval belongs to another conversation."
            )
        if row.action != action or row.canonical_action != canonical_operation(action, arguments):
            raise ConsentSecurityError(
                "APPROVAL_ARGUMENT_MISMATCH", "Action or arguments differ from the approval."
            )
