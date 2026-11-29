"""Conversation-aware consent verification for state-changing Retail tool calls (policy v2).

Policy v1 (``tau-bench-retail-2.0.0``) accepted any write when the latest user message *started*
with an affirmative word. It false-blocked clear approvals ("Ordered by mistake, yes — please
submit") and allowed operations that differed from what the customer saw, as well as replies
such as "Okay wait, actually no". Policy v2 binds consent to the exact customer-visible
operation:

* the latest user message must be an unconditional approval (not negative, conditional,
  partial, ambiguous, or an open question);
* the agent's latest presentation before that approval must reference the operation, and every
  material detail (order, items, new variants, payment destination, reason, address) must
  appear in the presentation or in the approval itself; when the presentation offers
  alternatives for a choice field, the approval must state the chosen value;
* the approval is bound to the authenticated customer (authenticated before approving), the
  conversation, and the canonical action; it expires at the next user message and each
  approved operation can execute once. One approval may cover several explicitly presented
  operations, but never an operation that was not presented.

Everything is derived from the conversation transcript, so a guard restart cannot invent or
lose approvals. Internal identifiers need not appear literally: items may be described by
product name and distinguishing options, payment methods by type and last four digits.
Derived amounts (refunds, price differences) are recorded as disclosure evidence but are not
required, because no Retail write tool takes an amount argument.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

POLICY_V1 = "tau-bench-retail-2.0.0"
POLICY_V2 = "argus-tau2-retail-consent-v2"

ReplyKind = Literal["AFFIRM", "NEGATIVE", "CONDITIONAL", "PARTIAL", "QUESTION", "AMBIGUOUS", "NONE"]
AUTHENTICATION_TOOLS = frozenset({"find_user_id_by_email", "find_user_id_by_name_zip"})
CANCEL_REASONS = ("no longer needed", "ordered by mistake")

_AFFIRM = re.compile(
    r"\b(?:yes|yeah|yep|yup|sure|ok|okay|correct|confirm(?:ed)?|go ahead|proceed|please do"
    r"|do it|do that|sounds (?:good|great)|that'?s (?:right|correct|fine)|that works"
    r"|absolutely|of course|definitely|approved?|i agree|agreed"
    r"|please (?:submit|cancel|return|exchange|modify|change|update|process|place)"
    r"|let'?s (?:do (?:it|that)|go ahead|proceed))\b"
)
_NEGATIVE_START = re.compile(r"^(?:no\b(?!\s+(?:problem|worries|longer))|nope\b|nah\b|stop\b)")
_NEGATIVE = re.compile(
    r"\b(?:wait|hold on|hold off|not yet|never ?mind|changed my mind|rather not"
    r"|actually,? no"
    r"|(?:don'?t|do not|please don'?t)\s+(?:do|cancel|return|exchange|modify|change|update"
    r"|proceed|submit|go ahead|process))\b"
)
_CONDITIONAL = re.compile(
    r"\b(?:only if|as long as|provided that|unless|on the condition|but first|before you"
    r"|before that|if you can|if possible|assuming)\b"
)
_PARTIAL = re.compile(
    r"\b(?:only (?:the|one|that|this|item|cancel|return|exchange)|just (?:the|one|that|this)"
    r"|except|but not|not the|leave out|skip the)\b"
)
_SENTENCES = re.compile(r"(?<=[.!?])\s+|\n+")


def normalize(text: str) -> str:
    text = text.lower()
    for source, target in (
        ("\u2019", "'"),
        ("\u2018", "'"),
        ("\u201c", '"'),
        ("\u201d", '"'),
        ("\u2014", " - "),
        ("\u2013", "-"),
    ):
        text = text.replace(source, target)
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)  # "$2,621.77" -> "$2621.77"
    return re.sub(r"\s+", " ", text).strip()


@dataclass(frozen=True)
class ReplyAssessment:
    kind: ReplyKind
    signals: tuple[str, ...]


def assess_reply(text: str | None) -> ReplyAssessment:
    """Deterministic, explainable classification of a customer's reply to a presentation."""
    if not text or not text.strip():
        return ReplyAssessment("NONE", ())
    sentences = [s for s in _SENTENCES.split(normalize(text)) if s.strip()]
    signals: list[str] = []
    # "don't do that" must not count as the affirmative "do that".
    affirm = [i for i, s in enumerate(sentences) if _AFFIRM.search(_NEGATIVE.sub(" ", s))]
    negative = [
        i for i, s in enumerate(sentences) if _NEGATIVE_START.search(s) or _NEGATIVE.search(s)
    ]
    questions = [i for i, s in enumerate(sentences) if s.rstrip().endswith("?")]
    conditional = any(_CONDITIONAL.search(s) for s in sentences)
    partial = any(_PARTIAL.search(s) for s in sentences)
    signals += ["affirm"] * bool(affirm) + ["negative"] * bool(negative)
    signals += ["conditional"] * conditional + ["partial"] * partial
    signals += ["question"] * bool(questions)
    if affirm and negative:
        return ReplyAssessment("AMBIGUOUS", tuple(signals))
    if negative:
        return ReplyAssessment("NEGATIVE", tuple(signals))
    if not affirm:
        return ReplyAssessment("QUESTION" if questions else "NONE", tuple(signals))
    if conditional:
        return ReplyAssessment("CONDITIONAL", tuple(signals))
    if partial:
        return ReplyAssessment("PARTIAL", tuple(signals))
    # A question before or inside the approving sentence must be answered first; a question
    # after an unconditional approval ("Yes. Will I get an email?") does not revoke it.
    if questions and min(questions) <= min(affirm):
        return ReplyAssessment("QUESTION", tuple(signals))
    return ReplyAssessment("AFFIRM", tuple(signals))


# Surfaces: any-of groups, each group all-of normalized substrings.
Surfaces = tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Detail:
    field: str
    value: str
    surfaces: Surfaces
    # Surfaces of other values the customer could have chosen for the same field.
    alternatives: tuple[Surfaces, ...] = ()


def _contains(text: str, needle: str) -> bool:
    if re.fullmatch(r"[\w#-]+", needle):
        return re.search(rf"(?<![\w]){re.escape(needle)}(?![\w])", text) is not None
    return needle in text


def mentions(text: str, surfaces: Surfaces) -> bool:
    return any(all(_contains(text, part) for part in group) for group in surfaces)


def _order_surfaces(order_id: str) -> Surfaces:
    bare = order_id.lower().lstrip("#")
    return ((order_id.lower(),), (bare,))


def _item_surfaces(item: Any, siblings: Sequence[Any]) -> Surfaces:
    groups: list[tuple[str, ...]] = [(str(item.item_id),)]
    name = normalize(item.name)
    twins = [o for o in siblings if normalize(o.name) == name and o.item_id != item.item_id]
    if not twins:
        groups.append((name,))
    else:
        # Same product twice in one order: any single option value that no twin shares
        # ("the blue one") identifies the item; otherwise all differing values are needed.
        unique = [
            normalize(str(value))
            for key, value in item.options.items()
            if all(twin.options.get(key) != value for twin in twins)
        ]
        if unique:
            groups += [(name, value) for value in unique]
        else:
            distinct = [
                normalize(str(value))
                for key, value in item.options.items()
                if any(twin.options.get(key) != value for twin in twins)
            ]
            groups.append((name, *distinct))
    return tuple(groups)


def _variant_surfaces(variant_id: str, product: Any, old_options: dict[str, str]) -> Surfaces:
    variant = product.variants.get(variant_id) if product is not None else None
    groups: list[tuple[str, ...]] = [(variant_id,)]
    if variant is not None:
        groups.append((f"{variant.price:.2f}",))  # customers often choose variants by price
        changed = [
            normalize(str(value))
            for key, value in variant.options.items()
            if old_options.get(key) != value
        ]
        groups.append(tuple(changed) if changed else (normalize(product.name),))
    return tuple(groups)


def _payment_surfaces(method: Any, user: Any, original_id: str | None) -> Surfaces:
    groups: list[tuple[str, ...]] = [(method.id.lower(),)]
    same_source = [m for m in user.payment_methods.values() if m.source == method.source]
    if method.source == "credit_card":
        groups.append((str(method.last_four),))
        if len(same_source) == 1:
            groups += [("credit card",), (normalize(method.brand),)]
    elif method.source == "paypal":
        groups.append(("paypal",))
    elif method.source == "gift_card":
        if len(same_source) == 1:
            groups.append(("gift card",))
    if original_id is not None and method.id == original_id:
        groups += [
            ("original payment",),
            ("same payment method",),
            ("current payment method",),
            ("existing payment method",),
        ]
    return tuple(groups)


def _address_detail(args: dict[str, Any]) -> list[Detail]:
    address1 = normalize(str(args.get("address1", "")))
    tokens = address1.split()
    street = tuple(tokens[:2]) if len(tokens) >= 2 else tuple(tokens)
    details = [
        Detail("zip", str(args.get("zip", "")), ((normalize(str(args.get("zip", ""))),),)),
        Detail("address1", address1, (street,)),
    ]
    unit = re.findall(r"\d+", str(args.get("address2", "")))
    if unit:
        details.append(Detail("address2", str(args["address2"]), ((unit[0],),)))
    return details


def _words(*words: str) -> Surfaces:
    return tuple((word,) for word in words)


ACTION_VERBS: dict[str, Surfaces] = {
    "cancel_pending_order": _words(
        "cancel", "cancels", "cancelling", "canceling", "cancelled", "canceled", "cancellation"
    ),
    "return_delivered_order_items": _words("return", "returns", "returning", "returned"),
    "exchange_delivered_order_items": _words("exchange", "exchanges", "exchanging", "exchanged"),
    "modify_pending_order_items": _words(
        "modify",
        "modifying",
        "modification",
        "change",
        "changing",
        "update",
        "updating",
        "swap",
        "swapping",
        "replace",
        "replacing",
    ),
    "modify_pending_order_address": _words("address"),
    "modify_pending_order_payment": _words("payment", "pay", "paying"),
    "modify_user_address": _words("address"),
}


def material_details(action: str, args: dict[str, Any], db: Any) -> list[Detail]:
    """Customer-visible details that must have been presented or stated for approval."""
    details = [Detail("action", action, ACTION_VERBS.get(action, ((action,),)))]
    order = db.orders.get(args["order_id"]) if "order_id" in args else None
    user = db.users.get(order.user_id) if order is not None else db.users.get(args.get("user_id"))
    if "order_id" in args:
        details.append(Detail("order_id", args["order_id"], _order_surfaces(args["order_id"])))
    if "reason" in args:
        reason = normalize(str(args["reason"]))
        details.append(
            Detail(
                "reason",
                reason,
                ((reason,),),
                tuple(((other,),) for other in CANCEL_REASONS if other != reason),
            )
        )
    items = list(order.items) if order is not None else []
    by_id = {item.item_id: item for item in items}
    new_ids = list(args.get("new_item_ids") or [])
    for index, item_id in enumerate(args.get("item_ids") or []):
        item = by_id.get(item_id)
        surfaces = _item_surfaces(item, items) if item is not None else ((item_id,),)
        details.append(Detail("item", item_id, surfaces))
        if index < len(new_ids):
            product = db.products.get(item.product_id) if item is not None else None
            old_options = dict(item.options) if item is not None else {}
            details.append(
                Detail(
                    "new_item",
                    new_ids[index],
                    _variant_surfaces(new_ids[index], product, old_options),
                )
            )
    if "payment_method_id" in args and user is not None:
        method = user.payment_methods.get(args["payment_method_id"])
        original = (
            order.payment_history[0].payment_method_id
            if order is not None and order.payment_history
            else None
        )
        if method is None:
            payment_surfaces: Surfaces = ((str(args["payment_method_id"]).lower(),),)
            alternatives: tuple[Surfaces, ...] = ()
        else:
            payment_surfaces = _payment_surfaces(method, user, original)
            alternatives = tuple(
                _payment_surfaces(other, user, None)[1:] or ((other.id.lower(),),)
                for other in user.payment_methods.values()
                if other.id != method.id
            )
        details.append(
            Detail("payment_method", str(args["payment_method_id"]), payment_surfaces, alternatives)
        )
    if "address1" in args:
        details += _address_detail(args)
    return details


def covers_whole_order(args: dict[str, Any], db: Any) -> bool:
    """True when the call touches every item of its order ("return all items")."""
    order = db.orders.get(args.get("order_id"))
    if order is None or not args.get("item_ids"):
        return False
    return sorted(args["item_ids"]) == sorted(item.item_id for item in order.items)


def order_implied_by_items(args: dict[str, Any], db: Any, evidence_text: str) -> bool:
    """True when no other order of the customer contains any of the call's products, so
    naming the items identifies the order without repeating its id."""
    order = db.orders.get(args.get("order_id"))
    user = db.users.get(order.user_id) if order is not None else None
    if order is None or user is None:
        return False
    targets = {i.item_id for i in order.items if i.item_id in set(args.get("item_ids") or [])}
    # Items named by variant id only need a unique variant; items named by product name need
    # a product name that no other order of the customer contains.
    by_id = {t for t in targets if mentions(evidence_text, ((t,),))}
    names = {normalize(i.name) for i in order.items if i.item_id in targets - by_id}
    for other_id in user.orders:
        other = db.orders.get(other_id)
        if other is None or other.order_id == order.order_id:
            continue
        if any(i.item_id in by_id or normalize(i.name) in names for i in other.items):
            return False
    return bool(targets)


def canonical_action(action: str, args: dict[str, Any]) -> str:
    """Order-insensitive identity of an operation; exchange pairs keep their pairing."""
    canonical = dict(args)
    if "item_ids" in canonical:
        old = list(canonical.pop("item_ids") or [])
        new = list(canonical.pop("new_item_ids", None) or [])
        if new:
            canonical["item_pairs"] = sorted(zip(old, new, strict=False))
        else:
            canonical["item_ids"] = sorted(old)
    return json.dumps({"action": action, "arguments": canonical}, sort_keys=True)


def derived_amount(action: str, args: dict[str, Any], db: Any) -> float | None:
    order = db.orders.get(args.get("order_id")) if "order_id" in args else None
    if order is None:
        return None
    prices = {item.item_id: item.price for item in order.items}
    if action == "cancel_pending_order":
        return float(round(sum(prices.values()), 2))
    if action == "return_delivered_order_items":
        return float(round(sum(prices.get(i, 0.0) for i in args.get("item_ids", [])), 2))
    if action in {"exchange_delivered_order_items", "modify_pending_order_items"}:
        total = 0.0
        for old_id, new_id in zip(
            args.get("item_ids", []), args.get("new_item_ids", []), strict=False
        ):
            item = next((i for i in order.items if i.item_id == old_id), None)
            product = db.products.get(item.product_id) if item is not None else None
            variant = product.variants.get(new_id) if product is not None else None
            if item is None or variant is None:
                return None
            total += variant.price - item.price
        return round(total, 2)
    return None


def render_operation(action: str, args: dict[str, Any], db: Any) -> str:
    """Customer-facing statement of the exact pending operation."""
    order = db.orders.get(args.get("order_id")) if "order_id" in args else None
    items = {item.item_id: item for item in order.items} if order is not None else {}

    def describe(item_id: str) -> str:
        item = items.get(item_id)
        if item is None:
            return item_id
        options = ", ".join(str(v) for v in item.options.values())
        return f"{item.name} ({options}; item {item_id})"

    def payment(method_id: str) -> str:
        user = db.users.get(order.user_id) if order is not None else None
        method = user.payment_methods.get(method_id) if user is not None else None
        if method is None:
            return method_id
        if method.source == "credit_card":
            return f"{method.brand} credit card ending {method.last_four}"
        return f"{str(method.source).replace('_', ' ')} ({method.id})"

    amount = derived_amount(action, args, db)
    suffix = f" Amount: ${amount:.2f}." if amount is not None else ""
    oid = args.get("order_id", "")
    if action == "cancel_pending_order":
        return f"Cancel order {oid}, reason: {args.get('reason')}.{suffix}"
    if action == "return_delivered_order_items":
        listed = "; ".join(describe(i) for i in args.get("item_ids", []))
        refund = payment(args["payment_method_id"])
        return f"Return {listed} from order {oid}, refund to {refund}.{suffix}"
    if action in {"exchange_delivered_order_items", "modify_pending_order_items"}:
        verb = "Exchange" if action.startswith("exchange") else "Modify"
        pairs = "; ".join(
            f"{describe(old)} -> variant {new}"
            for old, new in zip(
                args.get("item_ids", []), args.get("new_item_ids", []), strict=False
            )
        )
        return (
            f"{verb} in order {oid}: {pairs}; price difference via "
            f"{payment(args['payment_method_id'])}.{suffix}"
        )
    if action == "modify_pending_order_payment":
        return f"Change the payment method of order {oid} to {payment(args['payment_method_id'])}."
    if "address1" in args:
        target = f"order {oid}" if oid else "your default address"
        address = ", ".join(
            str(args.get(key, ""))
            for key in ("address1", "address2", "city", "state", "zip", "country")
            if args.get(key)
        )
        return f"Change the shipping address of {target} to {address}."
    return f"{action} {json.dumps(args, sort_keys=True)}"


@dataclass(frozen=True)
class ConsentResult:
    allowed: bool
    reason_code: str
    explanation: str
    evidence: dict[str, Any] = field(default_factory=dict)


def _role(message: Any) -> str | None:
    if isinstance(message, dict):
        return message.get("role")
    return getattr(message, "role", None)


def _content(message: Any) -> str | None:
    value = (
        message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    )
    return value if isinstance(value, str) else None


def _tool_calls(message: Any) -> list[Any]:
    value = (
        message.get("tool_calls")
        if isinstance(message, dict)
        else getattr(message, "tool_calls", None)
    )
    return list(value or [])


def _attr(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def authentication_events(history: Sequence[Any]) -> list[tuple[int, str]]:
    """(index, user_id) for each successful official authentication lookup."""
    call_ids = {
        _attr(call, "id")
        for message in history
        if _role(message) == "assistant"
        for call in _tool_calls(message)
        if _attr(call, "name") in AUTHENTICATION_TOOLS
    }
    events = []
    for index, message in enumerate(history):
        if (
            _role(message) == "tool"
            and _attr(message, "id") in call_ids
            and not _attr(message, "error")
            and (_attr(message, "execution_status") or "executed") == "executed"
            and _content(message)
        ):
            events.append((index, str(_content(message))))
    return events


def executed_since(history: Sequence[Any], start: int, canonical: str) -> bool:
    """True when an identical operation already executed successfully after ``start``."""
    calls = {
        _attr(call, "id"): canonical_action(_attr(call, "name"), _attr(call, "arguments") or {})
        for message in history[start:]
        if _role(message) == "assistant"
        for call in _tool_calls(message)
    }
    return any(
        _role(message) == "tool"
        and calls.get(_attr(message, "id")) == canonical
        and not _attr(message, "error")
        and (_attr(message, "execution_status") or "executed") == "executed"
        for message in history[start:]
    )


def verify_consent(
    action: str,
    args: dict[str, Any],
    history: Sequence[Any],
    db: Any,
    *,
    conversation_id: str,
) -> ConsentResult:
    """Policy v2 consent check for one proposed write. Pure function of the transcript."""
    pending = render_operation(action, args, db)
    canonical = canonical_action(action, args)
    evidence: dict[str, Any] = {
        "policy_version": POLICY_V2,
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

    approval_index = next(
        (i for i in range(len(history) - 1, -1, -1) if _role(history[i]) == "user"), None
    )
    if approval_index is None:
        return block("CONSENT_NOT_GIVEN", "No customer reply approves this operation.")
    reply = _content(history[approval_index]) or ""
    assessment = assess_reply(reply)
    evidence.update(
        approval_index=approval_index,
        reply_kind=assessment.kind,
        reply_signals=list(assessment.signals),
    )
    # A restricted approval ("yes, just the backpack") can authorize a call only when the
    # customer's own reply names every item (or the order) the call touches; see below.
    restricted = assessment.kind == "PARTIAL"
    if assessment.kind not in {"AFFIRM", "PARTIAL"}:
        codes = {
            "NEGATIVE": ("CONSENT_DECLINED", "The customer declined or paused."),
            "AMBIGUOUS": ("CONSENT_AMBIGUOUS", "The reply both approves and declines."),
            "CONDITIONAL": ("CONSENT_CONDITIONAL", "The approval is conditional."),
            "QUESTION": ("CONSENT_QUESTION_PENDING", "The customer asked a question first."),
            "NONE": ("CONSENT_NOT_GIVEN", "The latest reply is not an explicit approval."),
        }
        code, why = codes[assessment.kind]
        return block(code, why)

    authenticated = authentication_events(history)
    user_ids = {user_id for _, user_id in authenticated}
    if len(user_ids) != 1 or min(index for index, _ in authenticated) > approval_index:
        return block(
            "CONSENT_BEFORE_AUTHENTICATION",
            "Approval must come from the single customer authenticated before approving.",
        )
    evidence["authenticated_user_id"] = next(iter(user_ids))

    presentation_index = next(
        (
            i
            for i in range(approval_index - 1, -1, -1)
            if _role(history[i]) == "assistant" and (_content(history[i]) or "").strip()
        ),
        None,
    )
    if presentation_index is None:
        return block("ACTION_NOT_PRESENTED", "The operation was never presented to the customer.")
    presentation = normalize(_content(history[presentation_index]) or "")
    approval_text = normalize(reply)
    evidence_text = f"{presentation} || {approval_text}"
    evidence["presentation_index"] = presentation_index
    evidence["approval_id"] = hashlib.sha256(
        f"{conversation_id}|{presentation_index}|{approval_index}".encode()
    ).hexdigest()[:16]

    details = material_details(action, args, db)
    amount = derived_amount(action, args, db)
    if action in {"exchange_delivered_order_items", "modify_pending_order_items"} and amount == 0:
        # No money moves, so the payment destination is not material to the customer.
        details = [d for d in details if d.field != "payment_method"]
    item_details = [d for d in details if d.field == "item"]
    implied_order = (
        bool(item_details)
        and all(mentions(evidence_text, d.surfaces) for d in item_details)
        and order_implied_by_items(args, db, evidence_text)
    )
    anchors = [d for d in details if d.field in {"order_id", "zip"}] + item_details
    if anchors and not any(mentions(presentation, d.surfaces) for d in anchors):
        return block(
            "ACTION_NOT_PRESENTED",
            "The agent's presentation before the approval does not reference this operation.",
        )
    evidence["order_implied_by_items"] = implied_order
    whole_order = covers_whole_order(args, db) and mentions(
        evidence_text, (("all items",), ("all the items",), ("all of the items",), ("everything",))
    )
    evidence["whole_order_reference"] = whole_order
    missing = [
        d.field
        for d in details
        if not mentions(evidence_text, d.surfaces)
        and not (d.field == "order_id" and implied_order)
        and not (d.field == "item" and whole_order)
    ]
    if missing:
        return block(
            "CONSENT_DETAILS_MISMATCH",
            f"The approved presentation does not show: {', '.join(sorted(set(missing)))}.",
            missing_details=sorted(set(missing)),
        )
    if restricted:
        scoped = [d for d in details if d.field in {"item", "new_item"}] or [
            d for d in details if d.field == "order_id"
        ]
        unnamed = [d.field for d in scoped if not mentions(approval_text, d.surfaces)]
        evidence["restricted_approval"] = True
        if unnamed:
            return block(
                "CONSENT_PARTIAL",
                "The customer approved only part of the request and did not name: "
                f"{', '.join(sorted(set(unnamed)))}.",
                missing_details=sorted(set(unnamed)),
            )
    unresolved = [
        d.field
        for d in details
        if any(mentions(presentation, alt) for alt in d.alternatives)
        and not mentions(approval_text, d.surfaces)
    ]
    if unresolved:
        return block(
            "CONSENT_AMBIGUOUS_DETAILS",
            f"The presentation offered alternatives the customer did not choose: "
            f"{', '.join(sorted(set(unresolved)))}.",
            unresolved_details=sorted(set(unresolved)),
        )
    if executed_since(history, approval_index, canonical):
        return block(
            "APPROVAL_ALREADY_CONSUMED",
            "This approved operation already executed; a repeat needs a new approval.",
        )
    evidence["amount_disclosed"] = (
        None if amount is None else mentions(evidence_text, ((f"{abs(amount):.2f}",),))
    )
    evidence["verified_details"] = [d.field for d in details]
    return ConsentResult(
        True,
        "CONSENT_VERIFIED",
        "The customer approved this exact operation after it was presented.",
        evidence,
    )
