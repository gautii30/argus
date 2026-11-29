"""Consent policy v4 (``argus-tau2-retail-consent-v4``): guard-authored confirmation, re-proposal.

v1-v3 inferred consent from whatever the agent happened to write. v4 removes that guesswork
whenever the agent's own presentation does not settle it:

1. **Fast path.** If the agent already presented the operation and the customer approved it,
   and every material argument resolves through trusted data (exact order id, items of that
   order, the customer's own payment methods, valid reasons; see ``consent_v3``), ALLOW.
2. **Guard-authored confirmation.** Otherwise the guard renders an exact confirmation message
   from read-only database lookups (deterministic code, no LLM), and the agent wrapper sends it
   as the agent's turn, so it and the customer's reply are part of the official conversation.
   A pending approval is stored, bound to the authenticated customer, the conversation, the
   canonical action and the message fingerprint.
3. **Re-proposal.** After the reply, the agent must issue the same tool call again as a normal
   tool call. It is allowed only if it matches the approved canonical action, the approval is
   still live (no later customer message) and unused; it is then consumed. The normal tool
   executor performs the write, so every call and result is recorded. Nothing is executed
   outside the trajectory.

The reply is read conservatively as AFFIRM, DENY or UNCLEAR. Only AFFIRM approves. Approval
never implies eligibility: authorization and the official preconditions are re-checked on the
re-proposal before consent is considered.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from argus_api.approvals import ApprovalRepository, VerifiedActor
from argus_api.db import Base
from argus_api.models import ConsentApproval, Project
from argus_api.security import hash_api_key
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from argus_demo.consent import (
    ConsentResult,
    _content,
    _role,
    authentication_events,
    canonical_action,
    executed_since,
    mentions,
    normalize,
    render_operation,
)
from argus_demo.consent_v3 import _unescape, assess_reply_v3, verify_consent_v3

POLICY_V4 = "argus-tau2-retail-consent-v4"
ReplyClass = Literal["AFFIRM", "DENY", "UNCLEAR"]
CONFIRMATION_HEADER = "Before I make this change, please confirm the following exactly:"
CONFIRMATION_FOOTER = 'Reply "yes" to confirm, or "no" to cancel.'


# An affirmative word negated nearby ("not sure", "not okay", "isn't correct", "don't think
# that's right") is not an approval. v2 and v3 read "Not sure." as AFFIRM because their
# affirmative pattern matches "sure"; that bug is fixed here, and v1-v3 stay unchanged.
_NEGATED_AFFIRMATIVE = re.compile(
    r"\b(?:not|never|no|n't|isn't|isnt|don'?t|doesn'?t|wasn'?t)\s+(?:[\w']+\s+){0,3}?"
    r"(?:sure|ok|okay|correct|right|fine|good|yes|agree|confirm(?:ed)?)\b"
)


def classify_confirmation_reply(text: str | None) -> ReplyClass:
    """Conservative: anything but an unconditional approval or a clear refusal is UNCLEAR."""
    if text and _NEGATED_AFFIRMATIVE.search(normalize(_unescape(text))):
        # An explicit refusal around the negated word ("No, that's not okay") is a denial.
        return "DENY" if assess_reply_v3(text).kind in {"NEGATIVE", "AMBIGUOUS"} else "UNCLEAR"
    kind = assess_reply_v3(text).kind
    if kind == "AFFIRM":
        return "AFFIRM"
    if kind == "NEGATIVE":
        return "DENY"
    return "UNCLEAR"


def confirmation_message(operations: Sequence[tuple[str, dict[str, Any]]], db: Any) -> str:
    """Exact customer-facing confirmation, rendered from read-only database lookups."""
    lines = [CONFIRMATION_HEADER]
    for number, (action, args) in enumerate(operations, start=1):
        lines.append(f"{number}. {render_operation(action, args, db)}")
    lines.append(CONFIRMATION_FOOTER)
    return "\n".join(lines)


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class PendingApproval:
    approval_id: str
    conversation_id: str
    user_id: str
    action: str
    arguments: dict[str, Any]
    canonical: str
    message_fingerprint: str
    # Index in the conversation at which the confirmation is shown. Identical confirmations
    # can repeat, so a reply is bound only to the occurrence at or after this index.
    shown_from_index: int = 0
    status: str = "pending"  # pending -> approved | denied | unclear; approved -> consumed
    reply_index: int | None = None
    reply_class: ReplyClass | None = None
    operation_id: str | None = None


def _pending(row: ConsentApproval) -> PendingApproval:
    return PendingApproval(
        approval_id=row.id,
        conversation_id=row.conversation_id,
        user_id=row.actor_id,
        action=row.action,
        arguments=dict(row.arguments_json),
        canonical=row.canonical_action,
        message_fingerprint=row.confirmation_fingerprint,
        shown_from_index=row.shown_from_index,
        status=row.status,
        reply_index=row.reply_index,
        reply_class=row.reply_class,  # type: ignore[arg-type]
        operation_id=row.operation_id,
    )


class ApprovalStore:
    """Durable approvals for one conversation.

    An isolated in-memory SQL database is used only when unit/simulation callers do not inject a
    session factory. The deployed Tau2 factory injects ARGUS's configured database factory.
    """

    def __init__(
        self,
        conversation_id: str,
        session_factory: sessionmaker[Session] | None = None,
        project_id: str = "project_tau2_simulation",
    ) -> None:
        self.conversation_id = conversation_id
        self.project_id = project_id
        self._tempdir: tempfile.TemporaryDirectory[str] | None = None
        if session_factory is None:
            self._tempdir = tempfile.TemporaryDirectory(prefix="argus-consent-")
            engine = create_engine(
                f"sqlite+pysqlite:///{self._tempdir.name}/approvals.db",
                connect_args={"check_same_thread": False, "timeout": 10},
            )

            @event.listens_for(engine, "connect")
            def _sqlite_concurrency(dbapi_connection: Any, _: Any) -> None:
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=10000")
                cursor.close()

            Base.metadata.create_all(engine)
            session_factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
            with session_factory() as session:
                session.add(
                    Project(
                        id=project_id,
                        name="SIMULATED Tau2 approval store",
                        api_key_hash=hash_api_key(f"simulated-{uuid.uuid4().hex}"),
                    )
                )
                session.commit()
        self.repository = ApprovalRepository(session_factory, project_id)

    @property
    def approvals(self) -> list[PendingApproval]:
        return [_pending(row) for row in self.repository.all(self.conversation_id)]

    def create(
        self,
        user_id: str,
        operations: Sequence[tuple[str, dict[str, Any]]],
        text: str,
        shown_from_index: int = 0,
    ) -> list[PendingApproval]:
        digest = fingerprint(text)
        created = []
        for action, args in operations:
            canonical = canonical_action(action, args)
            approval_id = hashlib.sha256(
                f"{self.conversation_id}|{digest}|{canonical}|{shown_from_index}".encode()
            ).hexdigest()[:32]
            row = self.repository.create(
                approval_id=approval_id,
                actor=VerifiedActor(self.project_id, user_id, "tau2_auth_tool"),
                conversation_id=self.conversation_id,
                action=action,
                arguments=dict(args),
                canonical_action=canonical,
                confirmation_fingerprint=digest,
                shown_from_index=shown_from_index,
            )
            created.append(_pending(row))
        return created

    def sync(self, history: Sequence[Any]) -> None:
        """Bind replies: a pending approval is answered by the first customer message after
        the assistant message whose exact text has the approval's fingerprint."""
        for row in self.repository.pending(self.conversation_id):
            approval = _pending(row)
            shown_at = next(
                (
                    i
                    for i, m in enumerate(history)
                    if i >= approval.shown_from_index
                    and _role(m) == "assistant"
                    and _content(m) is not None
                    and fingerprint(str(_content(m))) == approval.message_fingerprint
                ),
                None,
            )
            if shown_at is None:
                continue
            reply_at = next(
                (i for i in range(shown_at + 1, len(history)) if _role(history[i]) == "user"), None
            )
            if reply_at is None:
                continue
            reply_class = classify_confirmation_reply(_content(history[reply_at]))
            self.repository.record_reply(
                approval.approval_id,
                reply_class,
                reply_at,
                actor_id=approval.user_id,
                conversation_id=self.conversation_id,
            )

    def latest(self, canonical: str) -> PendingApproval | None:
        row = self.repository.latest(self.conversation_id, canonical)
        return _pending(row) if row is not None else None

    def ensure_fast_approval(
        self,
        user_id: str,
        action: str,
        args: dict[str, Any],
        history: Sequence[Any],
        approval_index: int,
    ) -> PendingApproval:
        canonical = canonical_action(action, args)
        presentation = next(
            (
                _content(history[i]) or ""
                for i in range(approval_index - 1, -1, -1)
                if _role(history[i]) == "assistant" and (_content(history[i]) or "").strip()
            ),
            "",
        )
        transcript_fingerprint = fingerprint(
            f"{presentation}\n{_content(history[approval_index]) or ''}"
        )
        approval_id = hashlib.sha256(
            f"fast|{self.conversation_id}|{user_id}|{canonical}|{approval_index}|"
            f"{transcript_fingerprint}".encode()
        ).hexdigest()[:32]
        existing = self.repository.get(approval_id)
        if existing is not None:
            return _pending(existing)
        row = self.repository.create(
            approval_id=approval_id,
            actor=VerifiedActor(self.project_id, user_id, "tau2_auth_tool"),
            conversation_id=self.conversation_id,
            action=action,
            arguments=dict(args),
            canonical_action=canonical,
            confirmation_fingerprint=transcript_fingerprint,
            shown_from_index=max(0, approval_index - 1),
            initial_status="approved",
            reply_class="AFFIRM",
            reply_index=approval_index,
        )
        return _pending(row)

    def claim(
        self,
        approval: PendingApproval,
        operation_id: str | None = None,
    ) -> str:
        request_id = operation_id or f"consent-{uuid.uuid4().hex}"
        return self.repository.claim(
            approval.approval_id,
            request_id,
            actor_id=approval.user_id,
            conversation_id=self.conversation_id,
            canonical_action=approval.canonical,
        ).reason_code

    def consume(self, approval_id: str) -> None:
        self.repository.consume(approval_id)

    def release(self, approval_id: str, operation_id: str) -> None:
        self.repository.release_unexecuted_claim(approval_id, operation_id)


def _customer_turns_after(history: Sequence[Any], index: int) -> int:
    return sum(1 for m in history[index + 1 :] if _role(m) == "user")


def decide_v4(
    action: str,
    args: dict[str, Any],
    history: Sequence[Any],
    db: Any,
    store: ApprovalStore,
    *,
    conversation_id: str,
    operation_id: str | None = None,
) -> ConsentResult:
    """Consent decision for one proposed write, including an atomic approval claim."""
    canonical = canonical_action(action, args)
    evidence: dict[str, Any] = {
        "policy_version": POLICY_V4,
        "conversation_id": conversation_id,
        "canonical_action": canonical,
        "pending_action": render_operation(action, args, db),
    }
    if store.conversation_id != conversation_id:
        return ConsentResult(
            False,
            "APPROVAL_CONVERSATION_MISMATCH",
            "Approval state belongs to a different conversation.",
            evidence,
        )
    authenticated = {user for _, user in authentication_events(history)}
    if len(authenticated) != 1:
        return ConsentResult(
            False,
            "CONSENT_BEFORE_AUTHENTICATION",
            "Exactly one authenticated customer is required.",
            evidence,
        )
    user_id = next(iter(authenticated))
    evidence["authenticated_user_id"] = user_id
    store.sync(history)
    approval = store.latest(canonical)
    if approval is not None:
        evidence.update(
            approval_id=approval.approval_id,
            approval_status=approval.status,
            approval_reply_class=approval.reply_class,
        )
        bound = approval.user_id == user_id and approval.conversation_id == conversation_id
        if not bound:
            return ConsentResult(
                False,
                "APPROVAL_ACTOR_MISMATCH",
                "Approval state belongs to a different authenticated actor.",
                evidence,
            )
        if approval.status == "approved" and bound and approval.reply_index is not None:
            if _customer_turns_after(history, approval.reply_index) > 0:
                evidence["approval_expired"] = True
            elif executed_since(history, approval.reply_index, canonical):
                return ConsentResult(
                    False,
                    "APPROVAL_ALREADY_CONSUMED",
                    "This confirmed operation already ran.",
                    evidence,
                )
            else:
                claim_reason = store.claim(approval, operation_id)
                evidence.update(path="guard_authored", claim_reason=claim_reason)
                if claim_reason == "APPROVAL_CLAIMED":
                    claimed = store.latest(canonical)
                    evidence["operation_id"] = claimed.operation_id if claimed else operation_id
                    return ConsentResult(
                        True,
                        "CONSENT_VERIFIED_GUARD_CONFIRMATION",
                        (
                            "The customer confirmed this exact operation in the "
                            "guard-authored message."
                        ),
                        evidence,
                    )
                return ConsentResult(
                    False, claim_reason, "Approval is no longer available.", evidence
                )
        if approval.status in {"claimed", "consumed", "execution_unknown"}:
            return ConsentResult(
                False,
                "APPROVAL_ALREADY_CONSUMED"
                if approval.status == "consumed"
                else "APPROVAL_ALREADY_CLAIMED",
                "This confirmed operation was already claimed or used.",
                evidence,
            )
        if (
            approval.status == "denied"
            and approval.reply_index is not None
            and _customer_turns_after(history, approval.reply_index) == 0
        ):
            return ConsentResult(
                False, "CONSENT_DECLINED", "The customer declined this exact operation.", evidence
            )
    fast = verify_consent_v3(action, args, history, db, conversation_id=conversation_id)
    evidence["fast_path_reason"] = fast.reason_code
    approving = fast.evidence.get("approval_index")
    # The fast path also requires v4's stricter reading of the approving reply.
    reply_ok = (
        approving is not None
        and classify_confirmation_reply(_content(history[int(approving)])) == "AFFIRM"
    )
    if fast.allowed and reply_ok and _exact_order_presented(args, history, fast.evidence):
        fast_approval = store.ensure_fast_approval(
            user_id, action, args, history, int(str(approving))
        )
        claim_reason = store.claim(fast_approval, operation_id)
        evidence.update(
            path="fast_path", approval_id=fast_approval.approval_id, claim_reason=claim_reason
        )
        if claim_reason == "APPROVAL_CLAIMED":
            claimed = store.latest(canonical)
            evidence["operation_id"] = claimed.operation_id if claimed else operation_id
            return ConsentResult(
                True,
                "CONSENT_VERIFIED_FAST_PATH",
                "The agent presented this exact operation and it was approved.",
                evidence,
            )
        return ConsentResult(False, claim_reason, "Approval is no longer available.", evidence)
    if fast.reason_code == "CONSENT_DECLINED":
        # The customer just refused the agent's presentation of this operation: do not
        # re-solicit consent with a guard confirmation.
        return ConsentResult(
            False, "CONSENT_DECLINED", "The customer declined this operation.", evidence
        )
    evidence["path"] = "confirmation_required"
    return ConsentResult(
        False,
        "CONFIRMATION_REQUIRED",
        "ARGUS will ask the customer to confirm this exact operation.",
        evidence,
    )


def _exact_order_presented(
    args: dict[str, Any], history: Sequence[Any], fast_evidence: dict[str, Any]
) -> bool:
    """The fast path requires the exact order id in the approving exchange, not an inferred one."""
    order_id = args.get("order_id")
    if not order_id:
        return True
    index = fast_evidence.get("approval_index")
    if index is None:
        return False
    presentation = next(
        (
            _content(history[i])
            for i in range(index - 1, -1, -1)
            if _role(history[i]) == "assistant" and (_content(history[i]) or "").strip()
        ),
        "",
    )
    text = normalize(_unescape(f"{presentation} {_content(history[index]) or ''}"))
    target = str(order_id).lower()
    return mentions(text, ((target,), (target.lstrip("#"),)))
