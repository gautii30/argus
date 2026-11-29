"""Disposable real API used only by Playwright dashboard tests."""

import os
from pathlib import Path

import uvicorn
from argus_api import learn
from argus_api.config import Settings
from argus_api.db import Base
from argus_api.demo import run_scripted_demo
from argus_api.external_eval import import_calibration
from argus_api.main import create_app
from argus_api.models import Project
from argus_api.prompts import PromptRegistry
from argus_api.queue import MemoryPublisher
from argus_api.schemas import DemoRequest
from argus_api.seed import DEMO_PROJECT_ID, seed_database
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

API_KEY = "e2e_project_api_key_change_me"
ACTOR_TOKEN = "e2e_actor_token_change_me"
REVIEWER_TOKEN = "e2e_reviewer_token_change_me"
PILOT = Path(__file__).parent / "fixtures/learn/tau2-retail-pilot-v2-20261029T055555Z"
XCAL = Path(__file__).resolve().parents[1] / "experiments/swe-judge-calibration/results"

# Dashboard sections fetch concurrently. A file-backed disposable SQLite database gives each
# request its own connection; StaticPool would make unrelated request threads share one connection.
database_path = Path("/tmp") / f"argus-dashboard-e2e-{os.getpid()}.db"
engine = create_engine(
    f"sqlite+pysqlite:///{database_path}", connect_args={"check_same_thread": False}
)
Base.metadata.create_all(engine)
factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)

with factory() as session:
    seed_database(session, API_KEY, ACTOR_TOKEN)
    project = session.get(Project, DEMO_PROJECT_ID)
    assert project is not None
    publisher = MemoryPublisher()
    for order_id in ("order_shipped", "order_other"):
        run_scripted_demo(
            session,
            project,
            DemoRequest(order_id=order_id, guard_enabled=True),
            publisher,
            actor_id="customer_1",
        )
    learn.import_run(session, DEMO_PROJECT_ID, PILOT)
    learn.add_reviewer(session, DEMO_PROJECT_ID, "reviewer_e2e", REVIEWER_TOKEN)
    PromptRegistry(session, DEMO_PROJECT_ID).create_baseline(
        name="tau2-retail-agent",
        content="# E2E retail agent baseline\n\nFollow the retail policy.",
        policy_version="tau-bench-retail-2.0.0",
        created_by="e2e_fixture",
    )
    # The real committed stage-2 judge calibration (HISTORICAL EXTERNAL AGENT TRAJECTORIES).
    import_calibration(
        session,
        DEMO_PROJECT_ID,
        plan_path=XCAL / "frozen-plan-20261030.json",
        judgments_path=XCAL / "stage2-run-20261030.json",
        analysis_path=XCAL / "stage2-analysis-20261030.json",
        stage=2,
    )

settings = Settings(
    env="test",
    database_url=f"sqlite+pysqlite:///{database_path}",
    queue_backend="memory",
    cors_origins="http://127.0.0.1:3010",
    project_api_key=API_KEY,
)
app = create_app(settings=settings, session_factory=factory, publisher=MemoryPublisher())


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8010, log_level="warning")
