from pathlib import Path
from typing import Any

import pytest
from argus_api import demo_order, queue, seed
from argus_api.config import (
    LOCAL_DEFAULT_ACTOR_TOKEN,
    LOCAL_DEFAULT_PROJECT_KEY,
    Settings,
    aws_client_kwargs,
)
from argus_api.main import create_app
from argus_api.models import ActorCredential, Project
from argus_api.queue import MemoryPublisher
from argus_api.security import hash_api_key
from argus_worker import main as worker
from conftest import API_KEY
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

ROOT = Path(__file__).resolve().parents[1]


def production_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "env": "production",
        "database_url": "postgresql+psycopg://argus@database.internal/argus",
        "queue_backend": "sqs",
        "sqs_queue_url": "https://sqs.us-east-1.amazonaws.com/123456789012/argus-events",
        "cors_origins": "https://console.argus.example",
    }
    values.update(overrides)
    return Settings(**values)


@pytest.mark.parametrize(
    "overrides",
    [
        {"project_api_key": LOCAL_DEFAULT_PROJECT_KEY},
        {"demo_actor_token": LOCAL_DEFAULT_ACTOR_TOKEN},
        {"aws_access_key_id": "static", "aws_secret_access_key": "static-secret"},
        {"sqs_endpoint_url": "http://elasticmq:9324"},
        {"database_url": "sqlite:///production.db"},
        {"cors_origins": "http://localhost:3000"},
    ],
)
def test_production_configuration_rejects_development_or_static_values(
    overrides: dict[str, str],
) -> None:
    with pytest.raises(ValidationError, match="Unsafe production configuration"):
        production_settings(**overrides)


def test_explicit_development_key_fails_instead_of_starting_production() -> None:
    with pytest.raises(ValidationError, match="ARGUS_PROJECT_API_KEY must not be configured"):
        Settings(
            env="production",
            database_url="postgresql+psycopg://argus@database.internal/argus",
            cors_origins="https://console.argus.example",
            project_api_key=LOCAL_DEFAULT_PROJECT_KEY,
        )


def test_partial_aws_credentials_are_rejected() -> None:
    with pytest.raises(ValidationError, match="configured together"):
        Settings(aws_access_key_id="only-one-half")


def test_ecs_uses_boto_credential_chain_and_local_elasticmq_keeps_explicit_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def client(service: str, **kwargs: Any) -> object:
        calls.append({"service": service, **kwargs})
        return object()

    monkeypatch.setattr(queue.boto3, "client", client)
    monkeypatch.setattr(worker.boto3, "client", client)
    deployed = production_settings()
    queue.SqsPublisher(deployed)
    monkeypatch.setattr(worker, "get_settings", lambda: deployed)
    worker.TelemetryWorker()
    assert len(calls) == 2
    assert all("aws_access_key_id" not in call for call in calls)
    assert all("aws_secret_access_key" not in call for call in calls)
    assert all("endpoint_url" not in call for call in calls)

    local = Settings(_env_file=ROOT / ".env.example")
    kwargs = aws_client_kwargs(local)
    assert kwargs == {
        "region_name": "us-east-1",
        "endpoint_url": "http://elasticmq:9324",
        "aws_access_key_id": "local",
        "aws_secret_access_key": "local",
    }


def test_known_default_credentials_are_rejected_at_runtime_in_production(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session:
        session.add(
            Project(
                id="project_insecure_default",
                name="must not authenticate in production",
                api_key_hash=hash_api_key(LOCAL_DEFAULT_PROJECT_KEY),
            )
        )
        session.add(
            ActorCredential(
                project_id="project_demo",
                actor_id="insecure_default_actor",
                credential_hash=hash_api_key(LOCAL_DEFAULT_ACTOR_TOKEN),
            )
        )
        session.commit()
    app = create_app(
        settings=production_settings(queue_backend="memory", sqs_queue_url=None),
        session_factory=session_factory,
        publisher=MemoryPublisher(),
    )
    client = TestClient(app)
    project = client.get(
        "/overview", headers={"Authorization": f"Bearer {LOCAL_DEFAULT_PROJECT_KEY}"}
    )
    assert project.status_code == 401
    actor = client.post(
        "/guard",
        headers={
            "Authorization": f"Bearer {API_KEY}",
            "X-Argus-Actor-Token": LOCAL_DEFAULT_ACTOR_TOKEN,
        },
        json={
            "trace_id": "trace-production-default",
            "action": "cancel_order",
            "actor": {"customer_id": "client-claim"},
            "arguments": {"order_id": "order_pending"},
        },
    )
    assert actor.status_code == 401


def test_production_seed_refuses_before_migration_or_database_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = {"migration": False, "session": False}
    monkeypatch.setattr(seed, "get_settings", production_settings)

    def migration() -> None:
        called["migration"] = True

    class SessionMustNotOpen:
        def __call__(self) -> object:
            called["session"] = True
            raise AssertionError("production seed opened a database session")

    monkeypatch.setattr(seed, "upgrade_to_head", migration)
    monkeypatch.setattr(seed, "SessionLocal", SessionMustNotOpen())
    with pytest.raises(RuntimeError, match="outside development"):
        seed.main()
    assert called == {"migration": False, "session": False}


def test_seed_database_itself_rejects_non_development(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session, pytest.raises(RuntimeError, match="only in development"):
        seed.seed_database(
            session,
            "not-used-production-key",
            environment="production",
        )


def test_synthetic_order_cli_refuses_production_before_database_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(demo_order, "get_settings", production_settings)

    class SessionMustNotOpen:
        def __call__(self) -> object:
            raise AssertionError("production demo-order CLI opened a database session")

    monkeypatch.setattr(demo_order, "SessionLocal", SessionMustNotOpen())
    with pytest.raises(RuntimeError, match="outside development"):
        demo_order.main()


def test_runtime_container_stages_are_non_root_and_web_is_standalone() -> None:
    python_dockerfile = (ROOT / "infra/docker/python.Dockerfile").read_text()
    web_dockerfile = (ROOT / "infra/docker/web.Dockerfile").read_text()
    assert "USER 10001:10001" in python_dockerfile
    runtime = web_dockerfile.split("FROM node:22-alpine AS runtime", 1)[1]
    assert "USER 10001:10001" in runtime
    assert "/app/.next/standalone" in runtime
    assert "COPY --from=build /app ./" not in runtime
    assert 'CMD ["node", "server.js"]' in runtime


def test_production_iac_has_no_seed_task_or_static_aws_credentials() -> None:
    terraform = (ROOT / "infra/terraform/main.tf").read_text()
    assert "argus_api.seed" not in terraform
    assert "AWS_ACCESS_KEY_ID" not in terraform
    assert "AWS_SECRET_ACCESS_KEY" not in terraform
    assert 'aws_ecs_task_definition" "seed' not in terraform
    assert "task_role_arn            = aws_iam_role.web.arn" in terraform
    assert "execution_role_arn       = aws_iam_role.execution_unprivileged.arn" in terraform
