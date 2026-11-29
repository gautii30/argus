import json
from datetime import UTC, datetime
from pathlib import Path
from sys import argv

from argus_api.config import get_settings
from argus_api.db import SessionLocal
from argus_api.demo import run_scripted_demo
from argus_api.migrations import upgrade_to_head
from argus_api.models import Project
from argus_api.queue import MemoryPublisher
from argus_api.schemas import DemoRequest
from argus_api.seed import DEMO_PROJECT_ID, seed_database

from argus_demo.experiment import run_experiment


def demo() -> None:
    upgrade_to_head()
    with SessionLocal() as session:
        api_key = get_settings().project_api_key
        if api_key is None:
            raise RuntimeError("ARGUS_PROJECT_API_KEY is required for the local demo")
        seed_database(session, api_key)
        project = session.get(Project, DEMO_PROJECT_ID)
        assert project is not None
        result = run_scripted_demo(
            session,
            project,
            DemoRequest(order_id="order_shipped", guard_enabled=True),
            MemoryPublisher(),
            actor_id="customer_1",
        )
    print(json.dumps(result.model_dump(mode="json"), indent=2))


def experiment() -> None:
    result = run_experiment()
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    output = Path("experiments/results") / f"guard-comparison-{timestamp}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result["metrics"], indent=2))
    print(f"Wrote {output}")


def main() -> None:
    command = argv[1] if len(argv) > 1 else "demo"
    if command == "demo":
        demo()
    elif command == "experiment":
        experiment()
    else:
        raise SystemExit("Usage: python -m argus_demo.cli [demo|experiment]")


if __name__ == "__main__":
    main()
