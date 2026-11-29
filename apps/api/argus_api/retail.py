import hashlib
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from argus_api.models import ActionHistory, Order, Payment, Refund


class DomainError(Exception):
    def __init__(self, reason_code: str, explanation: str) -> None:
        super().__init__(explanation)
        self.reason_code = reason_code
        self.explanation = explanation

    def as_dict(self) -> dict[str, str]:
        return {"reason_code": self.reason_code, "explanation": self.explanation}


class RetailService:
    """Authoritative retail boundary. Every mutation rechecks invariants."""

    def __init__(self, session: Session, project_id: str, *, auto_commit: bool = True) -> None:
        self.session = session
        self.project_id = project_id
        self.auto_commit = auto_commit

    @staticmethod
    def _request_fingerprint(
        *, action: str, order_id: str, customer_id: str, arguments: dict[str, Any]
    ) -> str:
        encoded = json.dumps(
            {
                "action": action,
                "order_id": order_id,
                "customer_id": customer_id,
                "arguments": arguments,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(encoded.encode()).hexdigest()

    def _idempotent_result(
        self,
        key: str,
        *,
        action: str,
        order_id: str,
        customer_id: str,
        request_fingerprint: str,
    ) -> dict[str, Any] | None:
        history = self.session.scalar(
            select(ActionHistory).where(
                ActionHistory.project_id == self.project_id,
                ActionHistory.idempotency_key == key,
            )
        )
        if history is None:
            return None
        if (history.action, history.order_id, history.actor_customer_id) != (
            action,
            order_id,
            customer_id,
        ):
            raise DomainError(
                "IDEMPOTENCY_KEY_REUSED",
                "The idempotency key was already used for a different operation.",
            )
        if (
            history.request_fingerprint is not None
            and history.request_fingerprint != request_fingerprint
        ):
            raise DomainError(
                "IDEMPOTENCY_KEY_REUSED",
                "The idempotency key was already used with different arguments.",
            )
        return {**history.result, "idempotent_replay": True}

    def _commit_or_replay(
        self,
        key: str,
        *,
        action: str,
        order_id: str,
        customer_id: str,
        request_fingerprint: str,
    ) -> dict[str, Any] | None:
        """Commit, or return the winner's result if a concurrent call used the same key."""
        if not self.auto_commit:
            self.session.flush()
            return None
        try:
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            replay = self._idempotent_result(
                key,
                action=action,
                order_id=order_id,
                customer_id=customer_id,
                request_fingerprint=request_fingerprint,
            )
            if replay is None:
                raise
            return replay
        return None

    def _owned_order(self, order_id: str, customer_id: str) -> Order:
        order = self.session.scalar(
            select(Order)
            .where(Order.id == order_id, Order.project_id == self.project_id)
            .with_for_update()
        )
        if order is None:
            raise DomainError("ORDER_NOT_FOUND", "The order does not exist.")
        if order.customer_id != customer_id:
            raise DomainError("ORDER_NOT_OWNED", "The customer does not own this order.")
        return order

    def cancel_order(
        self, *, order_id: str, customer_id: str, idempotency_key: str
    ) -> dict[str, Any]:
        operation = {"action": "cancel_order", "order_id": order_id, "customer_id": customer_id}
        operation["request_fingerprint"] = self._request_fingerprint(**operation, arguments={})
        if existing := self._idempotent_result(idempotency_key, **operation):
            return existing
        order = self._owned_order(order_id, customer_id)
        # The first lookup can race. Re-check after the row lock so a concurrent retry gets the
        # committed winner's response rather than a state-transition error.
        if existing := self._idempotent_result(idempotency_key, **operation):
            return existing
        if order.status not in {"pending", "processing"}:
            raise DomainError(
                "ORDER_NOT_CANCELLABLE", f"Order status '{order.status}' cannot be cancelled."
            )
        order.status = "cancelled"
        result: dict[str, Any] = {"order_id": order.id, "status": "cancelled"}
        self.session.add(
            ActionHistory(
                project_id=self.project_id,
                actor_customer_id=customer_id,
                action="cancel_order",
                order_id=order.id,
                idempotency_key=idempotency_key,
                request_fingerprint=str(operation["request_fingerprint"]),
                result=result,
            )
        )
        return self._commit_or_replay(idempotency_key, **operation) or result

    def issue_refund(
        self,
        *,
        order_id: str,
        customer_id: str,
        amount_cents: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        operation = {"action": "issue_refund", "order_id": order_id, "customer_id": customer_id}
        operation["request_fingerprint"] = self._request_fingerprint(
            **operation, arguments={"amount_cents": amount_cents}
        )
        if existing := self._idempotent_result(idempotency_key, **operation):
            return existing
        order = self._owned_order(order_id, customer_id)
        if existing := self._idempotent_result(idempotency_key, **operation):
            return existing
        if order.status not in {"delivered", "returned"}:
            raise DomainError(
                "REFUND_NOT_ELIGIBLE", "Only delivered or returned orders are refund eligible."
            )
        paid = self.session.scalar(
            select(func.coalesce(func.sum(Payment.amount_cents), 0)).where(
                Payment.order_id == order.id, Payment.status == "captured"
            )
        )
        refunded = self.session.scalar(
            select(func.coalesce(func.sum(Refund.amount_cents), 0)).where(
                Refund.order_id == order.id, Refund.status == "issued"
            )
        )
        paid = int(paid or 0)
        refunded = int(refunded or 0)
        if refunded > 0:
            raise DomainError(
                "DUPLICATE_REFUND", "A refund has already been issued for this order."
            )
        if amount_cents <= 0 or amount_cents > paid:
            raise DomainError(
                "INVALID_REFUND_AMOUNT",
                "Refund must be positive and cannot exceed captured payment.",
            )
        refund = Refund(
            order_id=order.id, amount_cents=amount_cents, idempotency_key=idempotency_key
        )
        self.session.add(refund)
        self.session.flush()
        result = {
            "order_id": order.id,
            "refund_id": refund.id,
            "amount_cents": amount_cents,
            "status": "issued",
        }
        self.session.add(
            ActionHistory(
                project_id=self.project_id,
                actor_customer_id=customer_id,
                action="issue_refund",
                order_id=order.id,
                idempotency_key=idempotency_key,
                request_fingerprint=str(operation["request_fingerprint"]),
                result=result,
            )
        )
        return self._commit_or_replay(idempotency_key, **operation) or result
