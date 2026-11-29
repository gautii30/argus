"""OBSERVE audit: SDK -> API -> SQS -> worker -> PostgreSQL delivery guarantees.

Queue semantics (redelivery, visibility timeout, dead-lettering) are exercised against a real
SQS-compatible broker (local ElasticMQ, fresh uniquely named queues), not a mock. Those tests are
skipped when ElasticMQ is not reachable. Persistence uses the test database.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from argus_api.models import Project, TelemetryEvent
from argus_api.queue import MemoryPublisher, PublishError
from argus_api.security import hash_api_key
from argus_api.seed import DEMO_PROJECT_ID
from argus_api.telemetry import drain_memory_messages, persist_event, sanitize_event_for_queue
from argus_sdk.instrumentation import BufferedTelemetryEmitter
from argus_worker import main as worker_main
from conftest import API_KEY
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from .conftest import Recorder

AUTH = {"Authorization": f"Bearer {API_KEY}"}
ELASTICMQ = "http://localhost:9324"


def event(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "event_id": f"event_{uuid4().hex}",
        "trace_id": f"trace_{uuid4().hex}",
        "event_type": "agent_execution",
        "agent_version": "agent-v1",
        "prompt_version": "prompt-v1",
        "payload": {"simulation": "SIMULATED", "task_success": True},
        "provenance": "SIMULATED",
        "occurred_at": datetime.now(UTC).isoformat(),
    }
    body.update(overrides)
    return body


def rows(factory: sessionmaker[Session], project_id: str = DEMO_PROJECT_ID) -> int:
    with factory() as session:
        return int(
            session.scalar(
                select(func.count(TelemetryEvent.id)).where(TelemetryEvent.project_id == project_id)
            )
            or 0
        )


# --- Real SQS-compatible broker helpers --------------------------------------------------------


def sqs_client() -> Any:
    import boto3  # type: ignore[import-untyped]

    client = boto3.client(
        "sqs",
        endpoint_url=ELASTICMQ,
        region_name="us-east-1",
        aws_access_key_id="local",
        aws_secret_access_key="local",
    )
    try:
        client.list_queues()
    except Exception:
        pytest.skip("local ElasticMQ is not reachable on :9324")
    return client


def local_url(url: str) -> str:
    return url.replace("http://elasticmq:9324", ELASTICMQ)


def audit_queues(client: Any, visibility: int = 1, max_receive: int = 3) -> tuple[str, str]:
    name = f"audit-{uuid4().hex[:10]}"
    dlq = local_url(client.create_queue(QueueName=f"{name}-dlq")["QueueUrl"])
    dlq_arn = client.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"][
        "QueueArn"
    ]
    main = local_url(
        client.create_queue(
            QueueName=name,
            Attributes={
                "VisibilityTimeout": str(visibility),
                "RedrivePolicy": json.dumps(
                    {"deadLetterTargetArn": dlq_arn, "maxReceiveCount": str(max_receive)}
                ),
            },
        )["QueueUrl"]
    )
    return main, dlq


def depth(client: Any, url: str) -> int:
    attrs = client.get_queue_attributes(
        QueueUrl=url,
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )["Attributes"]
    return int(attrs["ApproximateNumberOfMessages"]) + int(
        attrs["ApproximateNumberOfMessagesNotVisible"]
    )


def make_worker(client: Any, queue_url: str) -> Any:
    worker = worker_main.TelemetryWorker.__new__(worker_main.TelemetryWorker)
    worker.client = client
    worker.queue_url = queue_url
    worker.running = True
    return worker


def run_worker_for(worker: Any, seconds: float) -> None:
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    time.sleep(seconds)
    worker.running = False
    thread.join(timeout=15)


def body(project_id: str, raw: dict[str, Any]) -> str:
    return json.dumps({"project_id": project_id, "event": sanitize_event_for_queue(raw)})


@pytest.fixture
def worker_db(
    session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> sessionmaker[Session]:
    monkeypatch.setattr(worker_main, "SessionLocal", session_factory)
    return session_factory


# --- Tests ---------------------------------------------------------------------------------------


def test_o01_duplicate_delivery_is_deduplicated(
    worker_db: sessionmaker[Session], recorder: Recorder
) -> None:
    worker = worker_main.TelemetryWorker.__new__(worker_main.TelemetryWorker)
    message = body(DEMO_PROJECT_ID, event())
    results = [worker.process(message) for _ in range(5)]
    recorder.check(
        "O01",
        "The same SQS message delivered 5 times",
        oracle="unique (project_id, event_id) => one row; every delivery acknowledged",
        expected={"rows": 1, "acked": [True] * 5},
        actual={"rows": rows(worker_db), "acked": results},
    )


def test_o02_crash_after_commit_before_ack_real_sqs(
    worker_db: sessionmaker[Session], recorder: Recorder
) -> None:
    client = sqs_client()
    main, dlq = audit_queues(client)
    client.send_message(QueueUrl=main, MessageBody=body(DEMO_PROJECT_ID, event()))
    # Crashing worker: commits the row, then dies before delete_message.
    first = client.receive_message(QueueUrl=main, WaitTimeSeconds=2)["Messages"][0]
    assert make_worker(client, main).process(first["Body"]) is True
    time.sleep(1.5)  # visibility timeout (1 s) elapses; SQS redelivers
    run_worker_for(make_worker(client, main), 4)
    recorder.check(
        "O02",
        "Worker commits the row, crashes before acknowledging; SQS redelivers to a new worker",
        oracle="at-least-once delivery + idempotent persistence => exactly one row, queue drained",
        expected={"rows": 1, "queue": 0, "dlq": 0},
        actual={"rows": rows(worker_db), "queue": depth(client, main), "dlq": depth(client, dlq)},
    )


def test_o03_database_outage_shorter_than_retry_budget(
    worker_db: sessionmaker[Session], recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = sqs_client()
    main, dlq = audit_queues(client)
    client.send_message(QueueUrl=main, MessageBody=body(DEMO_PROJECT_ID, event()))
    real = worker_main.persist_event
    failures = {"left": 2}

    def flaky(session: Session, project_id: str, raw: dict[str, Any]) -> bool:
        if failures["left"] > 0:
            failures["left"] -= 1
            raise ConnectionError("database restarting")
        return real(session, project_id, raw)

    monkeypatch.setattr(worker_main, "persist_event", flaky)
    run_worker_for(make_worker(client, main), 6)
    recorder.check(
        "O03",
        "PostgreSQL unavailable for the first 2 deliveries (crash before commit), then recovers",
        oracle="uncommitted message is not acknowledged => retried => persisted once",
        expected={"rows": 1, "queue": 0, "dlq": 0},
        actual={"rows": rows(worker_db), "queue": depth(client, main), "dlq": depth(client, dlq)},
    )


def test_o04_long_outage_dead_letters_then_redrive_recovers(
    worker_db: sessionmaker[Session], recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = sqs_client()
    main, dlq = audit_queues(client)
    valid = body(DEMO_PROJECT_ID, event())
    client.send_message(QueueUrl=main, MessageBody=valid)
    client.send_message(QueueUrl=main, MessageBody='{"poison": "SIMULATED malformed"}')
    real = worker_main.persist_event

    def down(*_: object, **__: object) -> bool:
        raise ConnectionError("database down")

    monkeypatch.setattr(worker_main, "persist_event", down)
    run_worker_for(make_worker(client, main), 7)
    dead_lettered = depth(client, dlq)
    rows_during_outage = rows(worker_db)
    # Operator redrive after recovery: move DLQ messages back to the main queue.
    monkeypatch.setattr(worker_main, "persist_event", real)
    moved = 0
    while True:
        batch = client.receive_message(QueueUrl=dlq, MaxNumberOfMessages=10, WaitTimeSeconds=1)
        if not batch.get("Messages"):
            break
        for m in batch["Messages"]:
            client.send_message(QueueUrl=main, MessageBody=m["Body"])
            client.delete_message(QueueUrl=dlq, ReceiptHandle=m["ReceiptHandle"])
            moved += 1
    run_worker_for(make_worker(client, main), 7)
    recorder.check(
        "O04",
        "Outage longer than 3 receives dead-letters valid and poison messages; redrive afterwards",
        oracle="valid event persisted once after redrive; poison message dead-letters again",
        expected={"dlq_after_outage": 2, "rows_during_outage": 0, "rows_after": 1, "dlq_after": 1},
        actual={
            "dlq_after_outage": dead_lettered,
            "rows_during_outage": rows_during_outage,
            "rows_after": rows(worker_db),
            "dlq_after": depth(client, dlq),
        },
        evidence={"redriven": moved},
    )


def test_o05_processing_longer_than_visibility_timeout(
    worker_db: sessionmaker[Session], recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = sqs_client()
    main, _dlq = audit_queues(client, visibility=1, max_receive=10)
    client.send_message(QueueUrl=main, MessageBody=body(DEMO_PROJECT_ID, event()))
    real = worker_main.persist_event
    calls = {"n": 0}
    lock = threading.Lock()

    def slow(session: Session, project_id: str, raw: dict[str, Any]) -> bool:
        with lock:
            calls["n"] += 1
        time.sleep(2.5)  # longer than the 1 s visibility timeout
        return real(session, project_id, raw)

    monkeypatch.setattr(worker_main, "persist_event", slow)
    workers = [make_worker(client, main) for _ in range(2)]
    threads = [threading.Thread(target=w.run, daemon=True) for w in workers]
    for t in threads:
        t.start()
    time.sleep(7)
    for w in workers:
        w.running = False
    for t in threads:
        t.join(timeout=15)
    recorder.check(
        "O05",
        "Processing (2.5 s) exceeds the visibility timeout (1 s) with two workers",
        oracle="duplicate concurrent processing happens; unique constraint keeps one row",
        expected={"rows": 1, "queue": 0, "processed_more_than_once": True},
        actual={
            "rows": rows(worker_db),
            "queue": depth(client, main),
            "processed_more_than_once": calls["n"] > 1,
        },
        evidence={"process_calls": calls["n"]},
    )


def test_o06_sdk_process_death_before_flush_loses_buffer(recorder: Recorder) -> None:
    sent: list[dict[str, Any]] = []

    async def scenario() -> tuple[int, int]:
        emitter = BufferedTelemetryEmitter("http://unused", "key", max_buffer=100, batch_size=50)

        async def send(batch: list[dict[str, Any]]) -> None:
            sent.extend(batch)

        emitter._send = send  # type: ignore[method-assign]
        for i in range(10):
            emitter.emit({"event_id": f"e{i}"})
        pending = emitter.pending_events
        # Process dies here: no close(), no flush(); the in-memory buffer is gone.
        del emitter
        return pending, len(sent)

    pending, delivered = asyncio.run(scenario())
    recorder.check(
        "O06",
        "Agent process dies with 10 events buffered in the SDK (no close/flush)",
        oracle="in-memory SDK buffer => buffered events are lost (at-most-once before admission)",
        expected={"buffered": 10, "delivered": 0},
        actual={"buffered": pending, "delivered": delivered},
    )


def test_o07_ordering_across_agents_is_by_occurred_at(
    client: TestClient,
    publisher: MemoryPublisher,
    session_factory: sessionmaker[Session],
    recorder: Recorder,
) -> None:
    base = datetime.now(UTC)
    agents = ["sre-agent-v1", "swe-agent-v1", "data-agent-v1"]
    events = [
        event(
            agent_version=agents[i % 3],
            occurred_at=(base + timedelta(seconds=(7 * i) % 30)).isoformat(),
        )
        for i in range(30)
    ]
    client.post("/events/batch", headers=AUTH, json={"events": events[::-1]})
    with session_factory() as session:
        drain_memory_messages(session, publisher.messages)
    traces = client.get("/traces", headers=AUTH, params={"limit": 100}).json()
    times = [t["occurred_at"] for t in traces]
    per_agent = {a: sum(t["agent_version"] == a for t in traces) for a in agents}
    recorder.check(
        "O07",
        "30 events from 3 agents admitted in reverse/interleaved order",
        oracle="no SQS delivery order; reads sort by occurred_at; exact attribution",
        expected={"sorted_desc": True, "per_agent": {a: 10 for a in agents}},
        actual={"sorted_desc": times == sorted(times, reverse=True), "per_agent": per_agent},
    )


def test_o08_tenant_isolation_and_event_id_namespace(
    client: TestClient,
    publisher: MemoryPublisher,
    session_factory: sessionmaker[Session],
    recorder: Recorder,
) -> None:
    with session_factory() as session:
        session.add(Project(id="p_b", name="B", api_key_hash=hash_api_key("tenant-b-key-1234")))
        session.commit()
    shared = event(event_id="event_shared_id")
    client.post("/events/batch", headers=AUTH, json={"events": [shared]})
    b = {"Authorization": "Bearer tenant-b-key-1234"}
    client.post("/events/batch", headers=b, json={"events": [{**shared, "trace_id": "trace_b"}]})
    with session_factory() as session:
        drain_memory_messages(session, publisher.messages)
    a_traces = client.get("/traces", headers=AUTH).json()
    b_traces = client.get("/traces", headers=b).json()
    recorder.check(
        "O08",
        "Two tenants send the same event_id; each reads traces",
        oracle="event ids are namespaced per project; each tenant sees only its own rows",
        expected={"a": ["event_shared_id"], "b": [("event_shared_id", "trace_b")]},
        actual={
            "a": [t["event_id"] for t in a_traces],
            "b": [(t["event_id"], t["trace_id"]) for t in b_traces],
        },
    )


@pytest.mark.parametrize(
    ("label", "headers"),
    [
        ("missing", {}),
        ("not bearer", {"Authorization": API_KEY}),
        ("wrong key", {"Authorization": "Bearer wrong-key-123456"}),
        ("local default key", {"Authorization": "Bearer argus_local_development_key_change_me"}),
    ],
)
def test_o09_wrong_credentials_are_not_admitted(
    client: TestClient,
    publisher: MemoryPublisher,
    recorder: Recorder,
    label: str,
    headers: dict[str, str],
) -> None:
    r = client.post("/events/batch", headers=headers, json={"events": [event()]})
    recorder.check(
        f"O09[{label}]",
        "Telemetry ingest with missing or wrong credentials",
        oracle="unauthenticated => 401 and nothing queued",
        expected={"status": 401, "queued": 0},
        actual={"status": r.status_code, "queued": len(publisher.messages)},
    )


SECRET_VALUES = [
    "4111111111111111",
    "sk-live-abcdef0123456789",
    "jane.secret@example.test",
    "123-45-6789",
    "hunter2pass",
]


def test_o10_deeply_nested_payload_secrets_are_dropped(recorder: Recorder) -> None:
    raw = event(
        payload={
            "simulation": "SIMULATED",
            "proposed_action": "cancel_order sk-live-abcdef0123456789",
            "guard_decision": {
                "decision": "ALLOW",
                "reason_code": "ORDER_CANCELLABLE",
                "explanation": "card 4111111111111111",
                "nested": {"deeper": {"password": "hunter2pass", "ssn": "123-45-6789"}},
            },
            "tool_error": {"reason_code": "X", "explanation": "email jane.secret@example.test"},
            "customer": {"email": "jane.secret@example.test", "cards": ["4111111111111111"]},
            "messages": [{"role": "user", "content": "my ssn is 123-45-6789"}],
        }
    )
    sanitized = json.dumps(sanitize_event_for_queue(raw))
    recorder.check(
        "O10",
        "Secrets nested 1-4 levels deep, in lists and inside allowlisted objects",
        oracle="only allowlisted keys with token-shaped values survive",
        expected=[],
        actual=[s for s in SECRET_VALUES if s in sanitized],
    )


@pytest.mark.parametrize(
    "field", ["trace_id", "agent_version", "prompt_version", "event_type", "parent_span_id"]
)
def test_o11_envelope_fields_cannot_carry_free_text(
    client: TestClient, publisher: MemoryPublisher, recorder: Recorder, field: str
) -> None:
    r = client.post(
        "/events/batch",
        headers=AUTH,
        json={"events": [event(**{field: "ssn 123-45-6789 jane@example.test"})]},
    )
    leaked = any("123-45-6789" in json.dumps(m) for m in publisher.messages)
    recorder.check(
        f"O11[{field}]",
        "PII placed in an envelope field instead of the payload",
        oracle="envelope identifiers must be token-shaped; free text is rejected before queueing",
        expected={"status": 422, "leaked_to_queue": False},
        actual={"status": r.status_code, "leaked_to_queue": leaked},
    )


def test_o12_admission_is_not_persistence(
    session_factory: sessionmaker[Session], recorder: Recorder
) -> None:
    from argus_api.config import Settings
    from argus_api.main import create_app

    class Failing:
        def publish(self, project_id: str, events: list[dict[str, Any]]) -> list[str]:
            raise PublishError("queue unavailable", accepted_ids=[events[0]["event_id"]])

    app = create_app(
        settings=Settings(
            database_url="sqlite://", queue_backend="memory", project_api_key=API_KEY
        ),
        session_factory=session_factory,
        publisher=Failing(),
    )
    batch = [event(), event()]
    r = TestClient(app).post("/events/batch", headers=AUTH, json={"events": batch})
    recorder.check(
        "O12",
        "Queue accepts only the first event of a batch, then fails",
        oracle="202 only after the whole batch is queued; partial acceptance reported, not hidden",
        expected={"status": 503, "accepted_reported": [batch[0]["event_id"]]},
        actual={
            "status": r.status_code,
            "accepted_reported": r.json()["detail"]["accepted_event_ids"],
        },
    )


def test_o13_batch_and_buffer_bounds(client: TestClient, recorder: Recorder) -> None:
    big = client.post("/events/batch", headers=AUTH, json={"events": [event() for _ in range(101)]})

    async def overflow() -> int:
        emitter = BufferedTelemetryEmitter("http://unused", "key", max_buffer=5)
        for i in range(8):
            emitter.emit({"event_id": f"e{i}"})
        return emitter.dropped_events

    recorder.check(
        "O13",
        "Batch above the 100-event limit; SDK buffer of 5 receives 8 events",
        oracle="bounded admission: oversize batch rejected; SDK drops and counts overflow",
        expected={"batch_status": 422, "sdk_dropped": 3},
        actual={"batch_status": big.status_code, "sdk_dropped": asyncio.run(overflow())},
    )


def test_o14_persist_event_idempotent_under_concurrency_sqlite_note(
    session_factory: sessionmaker[Session], recorder: Recorder
) -> None:
    raw = event()
    results = []
    for _ in range(3):
        with session_factory() as session:
            results.append(persist_event(session, DEMO_PROJECT_ID, raw))
    recorder.check(
        "O14",
        "persist_event called three times for one event",
        oracle="first stores, later calls report a duplicate (False) without error",
        expected=[True, False, False],
        actual=results,
    )
