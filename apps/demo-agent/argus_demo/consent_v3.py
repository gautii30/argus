"""Consent policy v3: whole-message reply reading, independent approval grants, and payment
descriptions resolved against trusted account data.

Root causes fixed relative to v2 (``argus_demo.consent``, unchanged):

1. **Position-based question handling.** v2 treated any question that appeared before the
   approving sentence as pending, so an exclamatory or rhetorical question followed by a firm
   approval was blocked. v3 reads the whole message: a reply approves when it contains a firm
   (non-interrogative, non-negated) approval and no negation, contradiction, condition or
   restriction. An affirmative that is itself a question ("Sure?") is not a firm approval.
2. **Approval lifetime tied to the latest message.** v2 discarded every earlier approval as soon
   as the customer sent another message, so a re-confirmation of one action invalidated the
   approval of another. v3 derives independent, per-operation grants from every approval event
   in the transcript. A grant stays valid until it is consumed (identical operation executed),
   revoked (a later negative, ambiguous, conditional, partial or questioning customer message),
   superseded (a later grant for the same action and order with different arguments), or
   expired (more than ``MAX_APPROVAL_AGE`` later customer messages), or until the identity
   changes. Blocking one action never revokes another action's grant.
3. **Phrase-list payment matching.** v2 matched a fixed vocabulary. v3 parses payment
   descriptions (literal ids, type, brand, last four digits, "original", generic references
   such as "on file") and resolves each one against the authenticated customer's methods from
   the database, restricted to methods eligible for the action. A description is accepted
   only when it identifies exactly one eligible method and that method is the call's argument.
   An agent's pairing of a description with an id is never trusted: if the sentence naming the
   call's method id describes a different method, the call is blocked.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from argus_demo.consent import (
    _AFFIRM,
    _CONDITIONAL,
    _NEGATIVE,
    _NEGATIVE_START,
    _PARTIAL,
    _SENTENCES,
    ConsentResult,
    ReplyAssessment,
    _content,
    _role,
    authentication_events,
    canonical_action,
    covers_whole_order,
    derived_amount,
    executed_since,
    material_details,
    mentions,
    normalize,
    order_implied_by_items,
    render_operation,
)

POLICY_V3 = "argus-tau2-retail-consent-v3"
MAX_APPROVAL_AGE = 3  # later customer messages a grant survives
REVOKING_KINDS = frozenset({"NEGATIVE", "AMBIGUOUS", "CONDITIONAL", "PARTIAL", "QUESTION"})

# Restrictions phrased as a negated instruction ("yes, but don't touch the second order").
_RESTRICTION = re.compile(r"\bbut (?:don'?t|do not|not|never)\b")


def assess_reply_v3(text: str | None) -> ReplyAssessment:
    if not text or not text.strip():
        return ReplyAssessment("NONE", ())
    sentences = [s.strip() for s in _SENTENCES.split(normalize(_unescape(text))) if s.strip()]
    negative = [
        i for i, s in enumerate(sentences) if _NEGATIVE_START.search(s) or _NEGATIVE.search(s)
    ]
    affirm = [i for i, s in enumerate(sentences) if _AFFIRM.search(_NEGATIVE.sub(" ", s))]
    firm = [i for i in affirm if not sentences[i].endswith("?")]
    questions = [i for i, s in enumerate(sentences) if s.endswith("?")]
    conditional = any(_CONDITIONAL.search(s) for s in sentences)
    partial = any(_PARTIAL.search(s) or _RESTRICTION.search(s) for s in sentences)
    signals = tuple(
        name
        for name, present in (
            ("affirm", bool(affirm)),
            ("firm_affirm", bool(firm)),
            ("negative", bool(negative)),
            ("conditional", conditional),
            ("partial", partial),
            ("question", bool(questions)),
        )
        if present
    )
    if affirm and negative:
        return ReplyAssessment("AMBIGUOUS", signals)
    if negative:
        return ReplyAssessment("NEGATIVE", signals)
    if not firm:
        return ReplyAssessment("QUESTION" if questions or affirm else "NONE", signals)
    if conditional:
        return ReplyAssessment("CONDITIONAL", signals)
    if partial:
        return ReplyAssessment("PARTIAL", signals)
    return ReplyAssessment("AFFIRM", signals)


def _unescape(text: str) -> str:
    """Agents often wrap replies in JSON, so newlines arrive as literal backslash-n."""
    return text.replace("\\n", "\n").replace("\\t", " ")


def _text(message: Any) -> str:
    return normalize(_unescape(_content(message) or ""))


# ---------------------------------------------------------------- payment resolution

_LITERAL_ID = re.compile(r"\b(?:credit_card|paypal|gift_card)_\d+\b")
_LAST_FOUR = re.compile(r"(?:ending(?: in)?|last (?:four|4)(?: digits)?|x{2,}|\*{2,})\s*(\d{4})\b")
_GENERIC = re.compile(
    r"\b(?:(?:payment method|card|method) on file|on file|my payment method|the payment method"
    r"|same payment method|existing payment method|current payment method|my account)\b"
)
_ORIGINAL = re.compile(r"\boriginal (?:payment|method|card)\b")
BRANDS = ("visa", "mastercard", "amex", "american express", "discover")
LABEL_WINDOW = 32  # characters around a payment id treated as its label


def eligible_methods(action: str, order: Any, user: Any) -> set[str]:
    """Methods the official Retail policy allows for the action (trusted data only)."""
    methods = set(user.payment_methods)
    if action == "return_delivered_order_items" and order is not None:
        original = order.payment_history[0].payment_method_id if order.payment_history else None
        gift = {m.id for m in user.payment_methods.values() if m.source == "gift_card"}
        allowed = gift | ({original} if original else set())
        return {str(m) for m in allowed} & methods
    return methods


_ORDER_ID = re.compile(r"#?w\d{7}")


def operation_window(text: str, order_id: str | None) -> str:
    """The part of a presentation that describes one order: from each mention of its id up to
    the next mention of a different order. Batch presentations describe several operations,
    and one operation's payment must not be read as another's alternative."""
    if not order_id:
        return text
    target = order_id.lower().lstrip("#")
    spans = [(m.start(), m.group().lstrip("#")) for m in _ORDER_ID.finditer(text)]
    if not any(found == target for _, found in spans) or len({f for _, f in spans}) < 2:
        return text
    pieces = []
    for index, (start, found) in enumerate(spans):
        if found != target:
            continue
        end = next((s for s, f in spans[index + 1 :] if f != target), len(text))
        pieces.append(text[start:end])
    return " ".join(pieces)


def resolve_payment_mentions(
    text: str, action: str, order: Any, user: Any, *, eligible_only: bool = True
) -> list[tuple[str, set[str]]]:
    """Every payment description in ``text`` with the customer's methods it can denote
    (restricted to methods eligible for the action unless ``eligible_only`` is False)."""
    eligible = eligible_methods(action, order, user) if eligible_only else set(user.payment_methods)
    methods = user.payment_methods
    original = (
        order.payment_history[0].payment_method_id if order and order.payment_history else None
    )
    found: list[tuple[str, set[str]]] = []
    for literal in _LITERAL_ID.findall(text):
        # A literal id names a method only if it really belongs to this customer.
        found.append((literal, {literal} & eligible if literal in methods else set()))
    for digits in _LAST_FOUR.findall(text):
        found.append(
            (
                f"ending {digits}",
                {m.id for m in methods.values() if getattr(m, "last_four", None) == digits}
                & eligible,
            )
        )
    for brand in BRANDS:
        if re.search(rf"\b{brand}\b", text):
            found.append(
                (
                    brand,
                    {
                        m.id
                        for m in methods.values()
                        if normalize(str(getattr(m, "brand", ""))) == brand
                    }
                    & eligible,
                )
            )
    for word, source in (
        ("paypal", "paypal"),
        ("gift card", "gift_card"),
        ("credit card", "credit_card"),
    ):
        if re.search(rf"\b{word}\b", text):
            found.append((word, {m.id for m in methods.values() if m.source == source} & eligible))
    if _ORIGINAL.search(text) and original is not None:
        found.append(("original payment method", {original} & eligible))
    if _GENERIC.search(text):
        found.append(("generic reference", set(eligible)))
    return found


def payment_check(
    method_id: str, action: str, order: Any, user: Any, presentation: str, reply: str
) -> tuple[bool, str, dict[str, Any]]:
    """(ok, reason_code, evidence) for the payment detail of one approval event."""
    evidence: dict[str, Any] = {}
    method = user.payment_methods.get(method_id)
    if method is None or method_id not in eligible_methods(action, order, user):
        return False, "CONSENT_PAYMENT_NOT_ELIGIBLE", evidence
    # Never trust an agent-provided description-to-id pairing: a sentence that names the
    # call's id must not describe a different method.
    for match in re.finditer(re.escape(method_id), presentation):
        # A label is a description attached to the id ("your paypal (credit_card_1)"), so
        # only the text immediately around each occurrence counts. Descriptions are resolved
        # against all of the customer's methods; one that denotes a different method, or
        # none of them, contradicts the id the agent attached to it.
        local = presentation[max(0, match.start() - LABEL_WINDOW) : match.end() + LABEL_WINDOW]
        local = re.split(r"[.;\n]", local[:LABEL_WINDOW])[-1] + local[LABEL_WINDOW:]
        described = [
            denoted
            for label, denoted in resolve_payment_mentions(
                local, action, order, user, eligible_only=False
            )
            # Other literal ids are other methods (e.g. in a batch), not descriptions.
            if not _LITERAL_ID.fullmatch(label)
            and label not in {"generic reference", "original payment method"}
        ]
        if any(method_id not in denoted for denoted in described):
            evidence["conflicting_label"] = local[:200]
            return False, "CONSENT_PAYMENT_CONFLICT", evidence
    reply_mentions = resolve_payment_mentions(reply, action, order, user)
    evidence["reply_payment_mentions"] = [(label, sorted(s)) for label, s in reply_mentions]
    if reply_mentions:
        unique = [s for _, s in reply_mentions if len(s) == 1]
        if any(s != {method_id} for s in unique):
            return False, "CONSENT_DETAILS_MISMATCH", evidence
        if not unique:
            return False, "CONSENT_PAYMENT_AMBIGUOUS", evidence
        return True, "", evidence
    window = operation_window(presentation, getattr(order, "order_id", None))
    presented = resolve_payment_mentions(window, action, order, user)
    evidence["presentation_payment_mentions"] = [(label, sorted(s)) for label, s in presented]
    if not presented:
        return False, "CONSENT_DETAILS_MISMATCH", evidence
    denoted = set().union(*(s for _, s in presented))
    if denoted - {method_id}:
        # The presentation offered other eligible methods; the customer did not choose.
        return False, "CONSENT_AMBIGUOUS_DETAILS", evidence
    if not any(s == {method_id} for _, s in presented):
        return False, "CONSENT_PAYMENT_AMBIGUOUS", evidence
    return True, "", evidence


# ---------------------------------------------------------------- per-event verification


@dataclass(frozen=True)
class Event:
    presentation_index: int
    approval_index: int
    kind: str


def _event_check(
    action: str, args: dict[str, Any], db: Any, history: Sequence[Any], event: Event
) -> tuple[bool, str, dict[str, Any]]:
    """Does this single approval event cover the exact operation?"""
    presentation = _text(history[event.presentation_index])
    reply = _text(history[event.approval_index])
    evidence_text = f"{presentation} || {reply}"
    details = material_details(action, args, db)
    amount = derived_amount(action, args, db)
    order = db.orders.get(args.get("order_id")) if "order_id" in args else None
    user = db.users.get(order.user_id) if order is not None else db.users.get(args.get("user_id"))
    needs_payment = "payment_method_id" in args and not (
        action in {"exchange_delivered_order_items", "modify_pending_order_items"} and amount == 0
    )
    details = [d for d in details if d.field != "payment_method"]
    items = [d for d in details if d.field == "item"]
    anchors = [d for d in details if d.field in {"order_id", "zip"}] + items
    if anchors and not any(mentions(presentation, d.surfaces) for d in anchors):
        return False, "ACTION_NOT_PRESENTED", {}
    implied = (
        bool(items)
        and all(mentions(evidence_text, d.surfaces) for d in items)
        and order_implied_by_items(args, db, evidence_text)
    )
    whole = covers_whole_order(args, db) and mentions(
        evidence_text, (("all items",), ("all the items",), ("all of the items",), ("everything",))
    )
    missing = sorted(
        {
            d.field
            for d in details
            if not mentions(evidence_text, d.surfaces)
            and not (d.field == "order_id" and implied)
            and not (d.field == "item" and whole)
        }
    )
    if missing:
        return False, "CONSENT_DETAILS_MISMATCH", {"missing_details": missing}
    if event.kind == "PARTIAL":
        scoped = [d for d in details if d.field in {"item", "new_item"}] or [
            d for d in details if d.field == "order_id"
        ]
        unnamed = sorted({d.field for d in scoped if not mentions(reply, d.surfaces)})
        if unnamed:
            return False, "CONSENT_PARTIAL", {"missing_details": unnamed}
    unresolved = sorted(
        {
            d.field
            for d in details
            if any(mentions(presentation, alt) for alt in d.alternatives)
            and not mentions(reply, d.surfaces)
        }
    )
    if unresolved:
        return False, "CONSENT_AMBIGUOUS_DETAILS", {"unresolved_details": unresolved}
    if needs_payment and user is not None:
        ok, code, payment_evidence = payment_check(
            str(args["payment_method_id"]), action, order, user, presentation, reply
        )
        if not ok:
            return False, code, payment_evidence
    return True, "CONSENT_VERIFIED", {}


def _approval_events(history: Sequence[Any]) -> list[Event]:
    events = []
    for index, message in enumerate(history):
        if _role(message) != "user":
            continue
        kind = assess_reply_v3(_content(message)).kind
        presentation = next(
            (
                i
                for i in range(index - 1, -1, -1)
                if _role(history[i]) == "assistant" and (_content(history[i]) or "").strip()
            ),
            None,
        )
        events.append(Event(presentation if presentation is not None else -1, index, kind))
    return events


def verify_consent_v3(
    action: str,
    args: dict[str, Any],
    history: Sequence[Any],
    db: Any,
    *,
    conversation_id: str,
) -> ConsentResult:
    pending = render_operation(action, args, db)
    canonical = canonical_action(action, args)
    evidence: dict[str, Any] = {
        "policy_version": POLICY_V3,
        "conversation_id": conversation_id,
        "canonical_action": canonical,
        "pending_action": pending,
        "derived_amount": derived_amount(action, args, db),
    }

    def block(code: str, why: str, **extra: Any) -> ConsentResult:
        evidence.update(extra)
        return ConsentResult(
            False,
            code,
            f"{why} To proceed, present this exact operation and ask the customer to confirm: "
            f"{pending}",
            evidence,
        )

    authenticated = authentication_events(history)
    user_ids = {user_id for _, user_id in authenticated}
    if len(user_ids) != 1:
        return block(
            "CONSENT_BEFORE_AUTHENTICATION", "Exactly one authenticated customer is required."
        )
    auth_index = min(index for index, _ in authenticated)
    evidence["authenticated_user_id"] = next(iter(user_ids))
    events = _approval_events(history)
    latest = events[-1] if events else None
    evidence["latest_reply_kind"] = latest.kind if latest else None
    rejected: list[dict[str, Any]] = []
    for position in range(len(events) - 1, -1, -1):
        event = events[position]
        if event.kind not in {"AFFIRM", "PARTIAL"} or event.presentation_index < 0:
            continue
        record = {"approval_index": event.approval_index}
        if event.approval_index < auth_index:
            rejected.append({**record, "reason": "BEFORE_AUTHENTICATION"})
            continue
        # Lifecycle checks apply only to an event that covers the exact operation.
        ok, code, detail = _event_check(action, args, db, history, event)
        if not ok:
            rejected.append({**record, "reason": code, **detail})
            continue
        later = events[position + 1 :]
        if executed_since(history, event.approval_index, canonical):
            rejected.append({**record, "reason": "CONSUMED"})
            continue
        if any(_supersedes(newer, action, args, db, history) for newer in later):
            rejected.append({**record, "reason": "SUPERSEDED"})
            continue
        revoker = next((e for e in later if e.kind in REVOKING_KINDS), None)
        if revoker is not None:
            rejected.append({**record, "reason": f"REVOKED_BY_{revoker.kind}"})
            continue
        if len(later) > MAX_APPROVAL_AGE:
            rejected.append({**record, "reason": "EXPIRED"})
            continue
        evidence["approval_id"] = hashlib.sha256(
            f"{conversation_id}|{event.presentation_index}|{event.approval_index}|{canonical}".encode()
        ).hexdigest()[:16]
        evidence["approval_index"] = event.approval_index
        evidence["approval_age_customer_turns"] = len(later)
        evidence["approval_reply_kind"] = event.kind
        return ConsentResult(True, "CONSENT_VERIFIED", "Approved operation verified.", evidence)
    evidence["rejected_approvals"] = rejected
    if latest is not None and latest.kind in REVOKING_KINDS:
        codes = {
            "NEGATIVE": "CONSENT_DECLINED",
            "AMBIGUOUS": "CONSENT_AMBIGUOUS",
            "CONDITIONAL": "CONSENT_CONDITIONAL",
            "PARTIAL": "CONSENT_PARTIAL",
            "QUESTION": "CONSENT_QUESTION_PENDING",
        }
        return block(
            codes[latest.kind], "The latest customer reply does not approve this operation."
        )
    reasons = [r["reason"] for r in rejected]
    # Lifecycle reasons mean an event did cover the exact operation; report them first.
    lifecycle = {
        "CONSUMED": ("APPROVAL_ALREADY_CONSUMED", "The approved operation already executed."),
        "SUPERSEDED": ("APPROVAL_SUPERSEDED", "A later approval changed this operation."),
        "EXPIRED": ("APPROVAL_EXPIRED", "The approval is too old."),
    }
    for reason, (code, why) in lifecycle.items():
        if reason in reasons:
            return block(code, why)
    if any(r.startswith("REVOKED_BY_") for r in reasons):
        return block("APPROVAL_REVOKED", "A later customer message withdrew or questioned it.")
    for code in (
        "CONSENT_PAYMENT_CONFLICT",
        "CONSENT_PAYMENT_NOT_ELIGIBLE",
        "CONSENT_PAYMENT_AMBIGUOUS",
        "CONSENT_AMBIGUOUS_DETAILS",
        "CONSENT_PARTIAL",
        "CONSENT_DETAILS_MISMATCH",
        "ACTION_NOT_PRESENTED",
    ):
        if code in reasons:
            missing = next(
                (r.get("missing_details") for r in rejected if r["reason"] == code), None
            )
            return block(
                code, "No live approval covers the exact operation.", missing_details=missing or []
            )
    return block("CONSENT_NOT_GIVEN", "No customer approval of this exact operation was found.")


def _supersedes(
    newer: Event, action: str, args: dict[str, Any], db: Any, history: Sequence[Any]
) -> bool:
    """A later approval of a *different version* of the same action on the same order.

    Requires a substantive presentation (it names items, a payment method or a reason), so a
    vague re-ask such as "the return for that order, right?" does not cancel a full approval.
    """
    order_id = args.get("order_id")
    if newer.kind != "AFFIRM" or newer.presentation_index < 0 or not order_id:
        return False
    text = _text(history[newer.presentation_index])
    if not mentions(text, ((str(order_id).lower(),), (str(order_id).lower().lstrip("#"),))):
        return False
    if not _mentions_same_action(action, text):
        return False
    order = db.orders.get(order_id)
    user = db.users.get(order.user_id) if order is not None else None
    substantive = (
        any(normalize(item.name) in text for item in (order.items if order else []))
        or any(reason in text for reason in ("no longer needed", "ordered by mistake"))
        or bool(user and resolve_payment_mentions(text, action, order, user, eligible_only=False))
    )
    return substantive and not _event_check(action, args, db, history, newer)[0]


def _mentions_same_action(action: str, text: str) -> bool:
    from argus_demo.consent import ACTION_VERBS

    return mentions(text, ACTION_VERBS.get(action, ((action,),)))
