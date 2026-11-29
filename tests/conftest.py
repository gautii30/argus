from collections.abc import Generator

import pytest
from argus_api.config import Settings
from argus_api.db import Base
from argus_api.main import create_app
from argus_api.queue import MemoryPublisher
from argus_api.seed import seed_database
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

API_KEY = "test_project_api_key_change_me"
ACTOR_TOKEN = "test_actor_token_change_me"


@pytest.fixture
def session_factory() -> Generator[sessionmaker[Session], None, None]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with factory() as session:
        seed_database(session, API_KEY, ACTOR_TOKEN)
    yield factory
    engine.dispose()


@pytest.fixture
def publisher() -> MemoryPublisher:
    return MemoryPublisher()


@pytest.fixture
def client(session_factory: sessionmaker[Session], publisher: MemoryPublisher) -> TestClient:
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        queue_backend="memory",
        project_api_key=API_KEY,
    )
    app = create_app(settings=settings, session_factory=session_factory, publisher=publisher)
    return TestClient(app)


@pytest.fixture
def auth() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {API_KEY}",
        "X-Argus-Actor-Token": ACTOR_TOKEN,
    }
