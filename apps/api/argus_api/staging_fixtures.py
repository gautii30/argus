"""Operator CLI that loads SYNTHETIC customers and orders into a staging deployment.

This is separate from ``argus_api.seed``, which stays development-only. Loading is allowed only
when ``ARGUS_ENV=staging`` *and* the operator passes ``--confirm-synthetic-staging-data``; any
other environment (including production and development) is refused. Credentials are read from
the environment, validated, stored only as hashes and never printed. The loader only inserts:
it never rotates an existing credential, modifies an order or deletes a row.
"""

from __future__ import annotations

import argparse
import os
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from argus_api.config import LOCAL_DEFAULT_ACTOR_TOKEN, LOCAL_DEFAULT_PROJECT_KEY, get_settings
from argus_api.db import SessionLocal
from argus_api.models import ActorCredential, Customer, Order, OrderItem, Payment, Project
from argus_api.security import hash_api_key

STAGING_PROJECT_ID = "project_staging_synthetic"
STAGING_CUSTOMERS = {
    "stg_customer_1": ("Synthetic Customer One", "stg-customer-1@example.test"),
    "stg_customer_2": ("Synthetic Customer Two", "stg-customer-2@example.test"),
}
CONFIRM_FLAG = "--confirm-synthetic-staging-data"
MIN_CREDENTIAL_LENGTH = 32


class StagingFixtureError(RuntimeError):
    pass


def require_staging(environment: str, confirmed: bool) -> None:
    if environment.strip().lower() != "staging":
        raise StagingFixtureError(
            "Synthetic staging data may be loaded only when ARGUS_ENV=staging "
            f"(got {environment!r})"
        )
    if not confirmed:
        raise StagingFixtureError(f"Pass {CONFIRM_FLAG} to load synthetic staging data")


def _check_credential(name: str, value: str | None) -> str:
    if not value or len(value.strip()) < MIN_CREDENTIAL_LENGTH:
        raise StagingFixtureError(f"{name} must be set to at least {MIN_CREDENTIAL_LENGTH} chars")
    value = value.strip()
    if value in {LOCAL_DEFAULT_PROJECT_KEY, LOCAL_DEFAULT_ACTOR_TOKEN}:
        raise StagingFixtureError(f"{name} must not be a local development default")
    return value


def bootstrap(
    session: Session,
    *,
    environment: str,
    confirmed: bool,
    project_key: str | None,
    actor_tokens: dict[str, str | None],
) -> list[str]:
    """Create the synthetic staging project, customers and actor credentials if missing."""
    require_staging(environment, confirmed)
    key = _check_credential("ARGUS_NEW_PROJECT_KEY", project_key)
    tokens = {
        customer_id: _check_credential(f"actor token for {customer_id}", token)
        for customer_id, token in actor_tokens.items()
    }
    if unknown := set(tokens) - set(STAGING_CUSTOMERS):
        raise StagingFixtureError(f"Unknown synthetic customers: {sorted(unknown)}")
    if len({key, *tokens.values()}) != len(tokens) + 1:
        raise StagingFixtureError("Project key and actor tokens must all be distinct")

    created: list[str] = []
    project = session.get(Project, STAGING_PROJECT_ID)
    if project is None:
        session.add(
            Project(
                id=STAGING_PROJECT_ID,
                name="ARGUS staging (SYNTHETIC data)",
                api_key_hash=hash_api_key(key),
            )
        )
        created.append(f"project {STAGING_PROJECT_ID}")
    elif project.api_key_hash != hash_api_key(key):
        raise StagingFixtureError("Staging project exists with a different key; not rotating it")
    for customer_id, (name, email) in STAGING_CUSTOMERS.items():
        if session.get(Customer, customer_id) is None:
            session.add(
                Customer(id=customer_id, project_id=STAGING_PROJECT_ID, email=email, name=name)
            )
            created.append(f"customer {customer_id}")
    for customer_id, token in tokens.items():
        existing = session.scalar(
            select(ActorCredential).where(
                ActorCredential.project_id == STAGING_PROJECT_ID,
                ActorCredential.actor_id == customer_id,
            )
        )
        if existing is None:
            session.add(
                ActorCredential(
                    project_id=STAGING_PROJECT_ID,
                    actor_id=customer_id,
                    credential_hash=hash_api_key(token),
                )
            )
            created.append(f"actor credential {customer_id}")
        elif existing.credential_hash != hash_api_key(token):
            raise StagingFixtureError(f"{customer_id} already has a different credential")
    session.commit()
    return created


def create_orders(
    session: Session,
    *,
    environment: str,
    confirmed: bool,
    customer_id: str,
    count: int,
    total_cents: int = 2599,
) -> list[str]:
    """Insert ``count`` fresh pending synthetic orders for one synthetic customer."""
    require_staging(environment, confirmed)
    if customer_id not in STAGING_CUSTOMERS or session.get(Customer, customer_id) is None:
        raise StagingFixtureError(f"{customer_id} is not a bootstrapped synthetic customer")
    if not 1 <= count <= 20:
        raise StagingFixtureError("count must be between 1 and 20")
    order_ids: list[str] = []
    for _ in range(count):
        order = Order(
            id=f"stg_order_{uuid4().hex[:12]}",
            project_id=STAGING_PROJECT_ID,
            customer_id=customer_id,
            status="pending",
            total_cents=total_cents,
        )
        order.items.append(
            OrderItem(
                sku="SKU-SYNTHETIC-STAGING",
                name="Synthetic staging item",
                quantity=1,
                unit_price_cents=total_cents,
            )
        )
        order.payments.append(Payment(amount_cents=total_cents, status="captured"))
        session.add(order)
        order_ids.append(order.id)
    session.commit()
    return order_ids


def main() -> None:
    parser = argparse.ArgumentParser(description="Load SYNTHETIC staging fixtures (staging only)")
    parser.add_argument(CONFIRM_FLAG, dest="confirmed", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "bootstrap",
        help="create the project and customers; reads ARGUS_NEW_PROJECT_KEY, "
        "ARGUS_NEW_ACTOR_TOKEN_1 and ARGUS_NEW_ACTOR_TOKEN_2",
    )
    orders = sub.add_parser("orders", help="insert fresh pending synthetic orders")
    orders.add_argument("--customer", default="stg_customer_1")
    orders.add_argument("--count", type=int, default=4)
    args = parser.parse_args()

    environment = get_settings().env
    with SessionLocal() as session:
        if args.command == "bootstrap":
            created = bootstrap(
                session,
                environment=environment,
                confirmed=args.confirmed,
                project_key=os.environ.get("ARGUS_NEW_PROJECT_KEY"),
                actor_tokens={
                    "stg_customer_1": os.environ.get("ARGUS_NEW_ACTOR_TOKEN_1"),
                    "stg_customer_2": os.environ.get("ARGUS_NEW_ACTOR_TOKEN_2"),
                },
            )
            print("SYNTHETIC staging bootstrap:", ", ".join(created) or "nothing new")
        else:
            ids = create_orders(
                session,
                environment=environment,
                confirmed=args.confirmed,
                customer_id=args.customer,
                count=args.count,
            )
            print(" ".join(ids))


if __name__ == "__main__":
    main()
