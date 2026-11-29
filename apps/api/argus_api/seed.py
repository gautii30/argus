from sqlalchemy import select
from sqlalchemy.orm import Session

from argus_api.config import get_settings
from argus_api.db import SessionLocal
from argus_api.migrations import upgrade_to_head
from argus_api.models import ActorCredential, Customer, Order, OrderItem, Payment, Project
from argus_api.security import hash_api_key

DEMO_PROJECT_ID = "project_demo"


def seed_database(
    session: Session,
    api_key: str,
    actor_token: str | None = None,
    *,
    environment: str = "development",
) -> None:
    if environment.strip().lower() != "development":
        raise RuntimeError("Synthetic demo seeding is allowed only in development")
    if session.get(Project, DEMO_PROJECT_ID) is None:
        session.add(
            Project(
                id=DEMO_PROJECT_ID, name="ARGUS Retail Demo", api_key_hash=hash_api_key(api_key)
            )
        )
    if session.get(Customer, "customer_1") is None:
        session.add_all(
            [
                Customer(
                    id="customer_1",
                    project_id=DEMO_PROJECT_ID,
                    email="alex@example.test",
                    name="Alex Rivera",
                ),
                Customer(
                    id="customer_2",
                    project_id=DEMO_PROJECT_ID,
                    email="sam@example.test",
                    name="Sam Chen",
                ),
            ]
        )
    orders = [
        ("order_pending", "customer_1", "pending", 7999),
        ("order_shipped", "customer_1", "shipped", 12999),
        ("order_delivered", "customer_1", "delivered", 5999),
        ("order_other", "customer_2", "pending", 4599),
    ]
    for order_id, customer_id, status, total in orders:
        if session.get(Order, order_id) is None:
            order = Order(
                id=order_id,
                project_id=DEMO_PROJECT_ID,
                customer_id=customer_id,
                status=status,
                total_cents=total,
            )
            order.items.append(
                OrderItem(
                    sku=f"SKU-{order_id.upper()}",
                    name="Demo retail item",
                    quantity=1,
                    unit_price_cents=total,
                )
            )
            order.payments.append(Payment(amount_cents=total, status="captured"))
            session.add(order)
    if actor_token is not None:
        existing = session.scalar(
            select(ActorCredential).where(
                ActorCredential.project_id == DEMO_PROJECT_ID,
                ActorCredential.actor_id == "customer_1",
            )
        )
        if existing is None:
            session.add(
                ActorCredential(
                    project_id=DEMO_PROJECT_ID,
                    actor_id="customer_1",
                    credential_hash=hash_api_key(actor_token),
                )
            )
    session.commit()


def main() -> None:
    settings = get_settings()
    if settings.env.strip().lower() != "development":
        raise RuntimeError("Refusing to run the synthetic seed job outside development")
    if settings.project_api_key is None:
        raise RuntimeError("ARGUS_PROJECT_API_KEY is required for the development seed job")
    upgrade_to_head()
    with SessionLocal() as session:
        seed_database(
            session,
            settings.project_api_key,
            settings.demo_actor_token,
            environment=settings.env,
        )
    print("Seeded project_demo and deterministic retail fixtures.")


if __name__ == "__main__":
    main()
