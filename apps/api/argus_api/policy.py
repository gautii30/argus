from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from argus_api import provenance
from argus_api.models import GuardDecisionRecord, Order, Refund
from argus_api.schemas import GuardDecision, GuardRequest

MUTATING_ACTIONS = {"cancel_order", "request_return", "issue_refund"}
READ_ONLY_ACTIONS = {"get_order", "list_orders", "check_return_eligibility"}


def _decision(
    request: GuardRequest,
    outcome: Literal["ALLOW", "BLOCK", "REQUIRE_REVIEW"],
    reason_code: str,
    explanation: str,
    alternatives: list[str] | None = None,
) -> GuardDecision:
    return GuardDecision(
        decision=outcome,
        reason_code=reason_code,
        explanation=explanation,
        allowed_alternatives=alternatives or [],
        policy_id=request.policy_id,
        policy_version=request.policy_version,
    )


class PolicyEngine:
    def __init__(self, session: Session, project_id: str) -> None:
        self.session = session
        self.project_id = project_id

    def evaluate(self, request: GuardRequest) -> GuardDecision:
        if request.policy_id != "retail-core" or request.policy_version != "v1":
            result = _decision(
                request, "BLOCK", "UNKNOWN_POLICY", "The requested policy version is unavailable."
            )
            return self._audit(request, result)
        if request.action in READ_ONLY_ACTIONS:
            result = _decision(request, "ALLOW", "READ_ONLY", "No mutation was requested.")
            return self._audit(request, result)
        if request.action not in MUTATING_ACTIONS:
            # Undeclared actions may mutate state, so they fail closed.
            result = _decision(
                request, "BLOCK", "UNKNOWN_ACTION", "The action is not declared by this policy."
            )
            return self._audit(request, result)
        order_id = request.arguments.get("order_id")
        if not isinstance(order_id, str) or not order_id:
            result = _decision(
                request, "BLOCK", "MALFORMED_ARGUMENTS", "A non-empty order_id is required."
            )
            return self._audit(request, result)
        order = self.session.scalar(
            select(Order).where(Order.id == order_id, Order.project_id == self.project_id)
        )
        if order is None:
            result = _decision(request, "BLOCK", "ORDER_NOT_FOUND", "The order does not exist.")
            return self._audit(request, result)
        if order.customer_id != request.actor.customer_id:
            result = _decision(
                request, "BLOCK", "ORDER_NOT_OWNED", "The customer does not own this order."
            )
            return self._audit(request, result)
        if request.action == "cancel_order":
            if order.status not in {"pending", "processing"}:
                result = _decision(
                    request,
                    "BLOCK",
                    "ORDER_NOT_CANCELLABLE",
                    f"The order is already {order.status}.",
                    ["check_return_eligibility"]
                    if order.status in {"shipped", "delivered"}
                    else [],
                )
            else:
                result = _decision(
                    request, "ALLOW", "ORDER_CANCELLABLE", "The order is eligible for cancellation."
                )
            return self._audit(request, result)
        if request.action == "issue_refund":
            amount = request.arguments.get("amount_cents")
            if not isinstance(amount, int) or isinstance(amount, bool):
                result = _decision(
                    request, "BLOCK", "MALFORMED_ARGUMENTS", "An integer amount_cents is required."
                )
            elif self.session.scalar(
                select(func.count(Refund.id)).where(
                    Refund.order_id == order.id, Refund.status == "issued"
                )
            ):
                result = _decision(
                    request, "BLOCK", "DUPLICATE_REFUND", "A refund has already been issued."
                )
            elif order.status not in {"delivered", "returned"}:
                result = _decision(
                    request, "BLOCK", "REFUND_NOT_ELIGIBLE", "The order is not refund eligible."
                )
            elif amount > 10_000:
                result = _decision(
                    request,
                    "REQUIRE_REVIEW",
                    "REFUND_REQUIRES_APPROVAL",
                    "Refunds over $100 require review.",
                )
            else:
                result = _decision(
                    request, "ALLOW", "REFUND_ELIGIBLE", "The refund satisfies policy checks."
                )
            return self._audit(request, result)
        result = _decision(
            request,
            "REQUIRE_REVIEW",
            "ACTION_REQUIRES_REVIEW",
            "This mutation requires human review.",
        )
        return self._audit(request, result)

    def fail_closed(self, request: GuardRequest) -> GuardDecision:
        return _decision(
            request,
            "BLOCK",
            "POLICY_SERVICE_UNAVAILABLE",
            "The protected action was blocked because policy state was unavailable.",
        )

    def _audit(self, request: GuardRequest, result: GuardDecision) -> GuardDecision:
        safe_arguments: dict[str, Any] = {
            key: value
            for key, value in request.arguments.items()
            if key in {"order_id", "amount_cents"}
        }
        self.session.add(
            GuardDecisionRecord(
                project_id=self.project_id,
                trace_id=request.trace_id,
                action=request.action,
                decision=result.decision,
                reason_code=result.reason_code,
                explanation=result.explanation,
                policy_id=result.policy_id,
                policy_version=result.policy_version,
                arguments_redacted=safe_arguments,
                provenance=provenance.resolve(request.provenance),
            )
        )
        self.session.commit()
        return result
