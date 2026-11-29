from uuid import uuid4

import pytest
from argus_api.config import LOCAL_DEFAULT_PROJECT_KEY, Settings
from argus_api.main import create_app
from argus_api.models import ActorCredential, Order, Project
from argus_api.queue import MemoryPublisher
from argus_api.staging_fixtures import (
    STAGING_PROJECT_ID,
    StagingFixtureError,
    bootstrap,
    create_orders,
)
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

PROJECT_KEY = "staging-project-key-" + "p" * 24
TOKEN_1 = "staging-actor-token-one-" + "a" * 16
TOKEN_2 = "staging-actor-token-two-" + "b" * 16


def load(session: Session, **overrides: object) -> list[str]:
    values: dict[str, object] = {
        "environment": "staging",
        "confirmed": True,
        "project_key": PROJECT_KEY,
        "actor_tokens": {"stg_customer_1": TOKEN_1, "stg_customer_2": TOKEN_2},
    }
    values.update(overrides)
    return bootstrap(session, **values)  # type: ignore[arg-type]


@pytest.mark.parametrize("environment", ["production", "development", "test", "Staging-2", ""])
def test_loader_refuses_every_environment_except_staging(
    session_factory: sessionmaker[Session], environment: str
) -> None:
    with session_factory() as session:
        with pytest.raises(StagingFixtureError, match="ARGUS_ENV=staging"):
            load(session, environment=environment)
        with pytest.raises(StagingFixtureError, match="ARGUS_ENV=staging"):
            create_orders(
                session,
                environment=environment,
                confirmed=True,
                customer_id="stg_customer_1",
                count=1,
            )
        assert session.get(Project, STAGING_PROJECT_ID) is None


def test_loader_requires_explicit_confirmation(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        with pytest.raises(StagingFixtureError, match="--confirm-synthetic-staging-data"):
            load(session, confirmed=False)
        assert session.get(Project, STAGING_PROJECT_ID) is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"project_key": None},
        {"project_key": "short"},
        {"project_key": LOCAL_DEFAULT_PROJECT_KEY},
        {"actor_tokens": {"stg_customer_1": None}},
        {"actor_tokens": {"stg_customer_1": PROJECT_KEY}},
        {"actor_tokens": {"customer_1": TOKEN_1}},
    ],
)
def test_loader_rejects_weak_reused_or_unknown_credentials(
    session_factory: sessionmaker[Session], overrides: dict[str, object]
) -> None:
    with session_factory() as session:
        with pytest.raises(StagingFixtureError):
            load(session, **overrides)
        assert session.get(Project, STAGING_PROJECT_ID) is None


def test_loader_is_insert_only_and_never_rotates(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        created = load(session)
        assert "project project_staging_synthetic" in created
        assert load(session) == []
        with pytest.raises(StagingFixtureError, match="different key"):
            load(session, project_key="another-staging-key-" + "z" * 20)
        stored = session.scalars(
            select(ActorCredential).where(ActorCredential.project_id == STAGING_PROJECT_ID)
        ).all()
        assert {c.actor_id for c in stored} == {"stg_customer_1", "stg_customer_2"}
        assert all(c.credential_hash not in {TOKEN_1, TOKEN_2} for c in stored)


def test_staging_api_consent_flow_on_synthetic_orders(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session:
        load(session)
        orders = create_orders(
            session, environment="staging", confirmed=True, customer_id="stg_customer_1", count=2
        )
    settings = Settings(
        env="staging",
        database_url="postgresql+psycopg://argus@db.internal/argus",
        queue_backend="memory",
        cors_origins="",
    )
    client = TestClient(
        create_app(settings=settings, session_factory=session_factory, publisher=MemoryPublisher())
    )
    headers = {"Authorization": f"Bearer {PROJECT_KEY}", "X-Argus-Actor-Token": TOKEN_1}
    other = {**headers, "X-Argus-Actor-Token": TOKEN_2}
    order_id = orders[0]
    conversation = f"c-{uuid4().hex}"

    proposal = client.post(
        "/consent/proposals",
        json={"conversation_id": conversation, "action": "cancel_order", "order_id": order_id},
        headers=headers,
    ).json()
    body = {
        "conversation_id": conversation,
        "operation_id": f"op-{uuid4().hex}",
        "action": "cancel_order",
        "arguments": {"order_id": order_id},
    }
    url = f"/consent/proposals/{proposal['approval_id']}/execute"
    assert client.post(url, json=body, headers=headers).status_code >= 400  # no consent yet
    reply = client.post(
        f"/consent/proposals/{proposal['approval_id']}/reply",
        json={"conversation_id": conversation, "reply": "yes"},
        headers=headers,
    )
    assert reply.status_code == 200
    assert client.post(url, json=body, headers=other).status_code >= 400  # other customer
    first = client.post(url, json=body, headers=headers)
    second = client.post(url, json=body, headers=headers)
    assert first.status_code == 200 and first.json()["idempotent_replay"] is False
    assert second.status_code == 200 and second.json()["idempotent_replay"] is True
    with session_factory() as session:
        assert session.get(Order, order_id).status == "cancelled"  # type: ignore[union-attr]
        assert session.get(Order, orders[1]).status == "pending"  # type: ignore[union-attr]

    # The local default key never authenticates in staging, and no CORS origin is allowed.
    denied = client.get(
        "/overview", headers={"Authorization": f"Bearer {LOCAL_DEFAULT_PROJECT_KEY}"}
    )
    assert denied.status_code == 401
    preflight = client.options(
        "/overview",
        headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in preflight.headers
