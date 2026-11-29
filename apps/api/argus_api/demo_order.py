"""Create one fresh synthetic pending order for the secure demo (insert only).

The secure demo intentionally does not reset business state, so each run needs a pending order
that has never been cancelled. This adds one; it never modifies or deletes existing rows.
"""

from __future__ import annotations

import sys
from uuid import uuid4

from argus_api.config import get_settings
from argus_api.db import SessionLocal
from argus_api.models import Order, OrderItem, Payment
from argus_api.seed import DEMO_PROJECT_ID


def create_demo_order(
    session: object, customer_id: str = "customer_1", total_cents: int = 2599
) -> str:
    order_id = f"order_demo_{uuid4().hex[:12]}"
    order = Order(
        id=order_id,
        project_id=DEMO_PROJECT_ID,
        customer_id=customer_id,
        status="pending",
        total_cents=total_cents,
    )
    order.items.append(
        OrderItem(
            sku="SKU-SYNTHETIC-DEMO",
            name="Synthetic demo item",
            quantity=1,
            unit_price_cents=total_cents,
        )
    )
    order.payments.append(Payment(amount_cents=total_cents, status="captured"))
    session.add(order)  # type: ignore[attr-defined]
    session.commit()  # type: ignore[attr-defined]
    return order_id


def main() -> None:
    settings = get_settings()
    if settings.env.strip().lower() != "development":
        raise RuntimeError("Refusing to create synthetic demo orders outside development")
    customer_id = sys.argv[1] if len(sys.argv) > 1 else "customer_1"
    with SessionLocal() as session:
        print(create_demo_order(session, customer_id))


if __name__ == "__main__":
    main()
