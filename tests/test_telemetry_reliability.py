import asyncio
from typing import Any

import httpx
import pytest
from argus_api.config import Settings
from argus_api.main import create_app
from argus_api.models import Order
from argus_api.queue import PublishError
from argus_sdk import BufferedTelemetryEmitter
from argus_worker import main as worker_main
from conftest import API_KEY
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker


class FailingPublisher:
    def publish(self, project_id: str, events: list[dict[str, Any]]) -> list[str]:
        raise PublishError("queue unavailable")


def test_telemetry_failure_does_not_change_committed_demo_outcome(
    session_factory: sessionmaker[Session], auth: dict[str, str]
) -> None:
    settings = Settings(queue_backend="memory", project_api_key=API_KEY)
    app = create_app(
        settings=settings, session_factory=session_factory, publisher=FailingPublisher()
    )
    response = TestClient(app).post(
        "/demo/run",
        headers=auth,
        json={"order_id": "order_pending", "guard_enabled": True},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["task_success"] is True
    assert result["telemetry_status"] == "failed"
    with session_factory() as session:
        order = session.get(Order, "order_pending")
        assert order is not None and order.status == "cancelled"


@pytest.mark.asyncio
async def test_sdk_retries_failed_batch_instead_of_losing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitter = BufferedTelemetryEmitter("http://argus.invalid", "key", batch_size=2)
    sent: list[list[str]] = []
    outage = {"active": True}

    async def send(batch: list[dict[str, Any]]) -> None:
        if outage["active"]:
            raise httpx.ConnectError("down")
        sent.append([event["event_id"] for event in batch])

    monkeypatch.setattr(emitter, "_send", send)
    for index in range(3):
        assert emitter.emit({"event_id": f"e{index}"})
    with pytest.raises(httpx.ConnectError):
        await emitter.flush()
    assert emitter.pending_events == 3
    assert emitter.dropped_events == 0

    outage["active"] = False
    await emitter.close()
    assert sent == [["e0", "e1"], ["e2"]]
    assert emitter.pending_events == 0
    assert emitter.failed_sends == 1


@pytest.mark.asyncio
async def test_sdk_close_counts_undeliverable_events_as_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emitter = BufferedTelemetryEmitter("http://argus.invalid", "key")

    async def send(batch: list[dict[str, Any]]) -> None:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(emitter, "_send", send)
    emitter.emit({"event_id": "e0"})
    await emitter.close()
    assert emitter.dropped_events == 1
    assert emitter.pending_events == 0


def test_worker_survives_queue_outage_and_deletes_only_processed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = worker_main.TelemetryWorker.__new__(worker_main.TelemetryWorker)
    worker.queue_url = "queue"
    worker.running = True
    deleted: list[str] = []
    calls = {"receive": 0}

    class FakeClient:
        def receive_message(self, **_: Any) -> dict[str, Any]:
            calls["receive"] += 1
            if calls["receive"] == 1:
                raise ConnectionError("queue down")
            worker.running = False
            return {
                "Messages": [
                    {"Body": "ok", "ReceiptHandle": "good"},
                    {"Body": "bad", "ReceiptHandle": "bad"},
                ]
            }

        def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None:
            deleted.append(ReceiptHandle)

    worker.client = FakeClient()
    monkeypatch.setattr(worker, "process", lambda body: body == "ok")
    monkeypatch.setattr(worker_main.time, "sleep", lambda _: None)
    worker.run()
    assert calls["receive"] == 2
    assert deleted == ["good"]


def test_worker_process_reports_failure_when_commit_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A database failure during persistence must leave the message undeleted for redelivery."""
    worker = worker_main.TelemetryWorker.__new__(worker_main.TelemetryWorker)

    class FailingSession:
        def __enter__(self) -> "FailingSession":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    def failing_persist(*_: object, **__: object) -> bool:
        raise ConnectionError("database restarting")

    monkeypatch.setattr(worker_main, "SessionLocal", FailingSession)
    monkeypatch.setattr(worker_main, "persist_event", failing_persist)
    body = '{"project_id": "p", "event": {"event_id": "e1"}}'
    assert worker.process(body) is False
    monkeypatch.setattr(worker_main, "persist_event", lambda *_: False)  # duplicate absorbed
    assert worker.process(body) is True


def test_ingest_holds_no_database_session_during_queue_publish(
    session_factory: Any, auth: dict[str, str]
) -> None:
    """Regression: holding the auth session through the publish exhausted the pool under load."""
    from argus_api.config import Settings
    from argus_api.main import create_app
    from fastapi.testclient import TestClient
    from sqlalchemy import event as sa_event

    open_sessions = {"n": 0}

    class CountingFactory:
        def __call__(self) -> Any:
            session = session_factory()
            open_sessions["n"] += 1

            @sa_event.listens_for(session, "after_transaction_end")
            def _noop(*_: Any) -> None:
                return None

            original_close = session.close

            def close() -> None:
                open_sessions["n"] -= 1
                original_close()

            session.close = close  # type: ignore[method-assign]
            return session

    observed: list[int] = []

    class ObservingPublisher:
        def publish(self, project_id: str, events: list[dict[str, Any]]) -> list[str]:
            observed.append(open_sessions["n"])
            return [str(e["event_id"]) for e in events]

    settings = Settings(database_url="sqlite+pysqlite:///:memory:", queue_backend="memory")
    app = create_app(
        settings=settings, session_factory=CountingFactory(), publisher=ObservingPublisher()
    )  # type: ignore[arg-type]
    event = {
        "event_id": "e-1",
        "trace_id": "t",
        "event_type": "x",
        "agent_version": "a",
        "prompt_version": "p",
        "payload": {},
        "occurred_at": "2026-10-29T00:00:00+00:00",
    }
    response = TestClient(app).post("/events/batch", headers=auth, json={"events": [event]})
    assert response.status_code == 202
    assert observed == [0]


@pytest.mark.asyncio
async def test_sdk_close_does_not_lose_a_batch_cancelled_mid_send() -> None:
    """Regression (load test): close() cancelled an in-flight send and the batch vanished."""
    started = asyncio.Event()
    sent: list[list[str]] = []

    class SlowEmitter(BufferedTelemetryEmitter):
        async def _send(self, batch: list[dict[str, Any]]) -> None:
            if not sent and not started.is_set():
                started.set()
                await asyncio.sleep(10)  # cancelled by close()
            sent.append([e["event_id"] for e in batch])

    emitter = SlowEmitter("http://test", "key")
    emitter.emit({"event_id": "e1"})
    emitter.start()
    await asyncio.wait_for(started.wait(), 2)
    await emitter.close()
    assert sent == [["e1"]]
    assert emitter.dropped_events == 0
