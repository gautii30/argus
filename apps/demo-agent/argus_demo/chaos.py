"""Failure injection with event-level reconciliation (synthetic telemetry, no LLM calls).

Scenarios, each on a freshly reset disposable stack (``infra/loadtest/docker-compose.yml``):

- ``worker-kill``: SIGKILL the worker during sustained load, keep it down for a while, then
  start it again.
- ``postgres-restart``: stop PostgreSQL during sustained load, then start it again, while API
  requests continue.
- ``auth-probe`` (runs inside the PostgreSQL outage): classify ingest responses to show
  whether authentication depends on the database.

Every client-generated event id is reconciled into: accepted (202, or listed in a 503
partial-publish response), rejected (HTTP error), timed out or unreachable, persisted,
dead-lettered (read from the DLQ), and still queued. Zero accepted-event loss is claimed only
if every accepted id is persisted.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3  # type: ignore[import-untyped]
import httpx
import psycopg

from argus_demo.loadtest import (
    DEFAULT_API,
    DEFAULT_DB,
    DEFAULT_SQS,
    DLQ_PATH,
    QUEUE_PATH,
    percentiles,
)

COMPOSE = ["docker-compose", "-p", "argus-loadtest", "-f", "infra/loadtest/docker-compose.yml"]
KEY = "argus_local_development_key_change_me"


def sh(*args: str) -> str:
    return subprocess.run(list(args), capture_output=True, text=True, check=False).stdout.strip()


def container(service: str) -> str:
    return f"argus-loadtest-{service}-1"


class Ledger:
    """Per-event client-side outcomes."""

    def __init__(self) -> None:
        self.sent: dict[str, float] = {}
        self.accepted: dict[str, float] = {}
        self.rejected: dict[str, str] = {}
        self.timed_out: dict[str, str] = {}
        self.responses: list[dict[str, Any]] = []
        self.lock = threading.Lock()


def event(run_id: str, agent: str, seq: int) -> dict[str, Any]:
    now = time.time()
    return {
        "event_id": uuid.uuid4().hex,
        "trace_id": f"{run_id[:8]}-{agent}",
        "event_type": "chaos.step",
        "agent_version": agent,
        "prompt_version": "chaos-v1",
        "payload": {"run_id": run_id, "agent_id": agent, "seq": seq, "client_sent_at": now},
        "duration_ms": 1,
        "task_success": None,
        "provenance": "SIMULATED",
        "occurred_at": datetime.fromtimestamp(now, UTC).isoformat(),
    }


async def generate(
    api: str, run_id: str, rate: float, seconds: float, agents: int, batch: int, ledger: Ledger
) -> None:
    """Paced batches from ``agents`` identities; every event id's outcome is recorded."""
    interval = batch / rate
    start = time.time()
    seqs: Counter[str] = Counter()
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
        tasks: list[asyncio.Task[None]] = []
        n = 0
        while time.time() - start < seconds:
            agent = f"chaos-agent-{n % agents:03d}"
            events = []
            for _ in range(batch):
                events.append(event(run_id, agent, seqs[agent]))
                seqs[agent] += 1
            tasks.append(asyncio.create_task(post(client, api, events, ledger)))
            n += 1
            await asyncio.sleep(max(0.0, start + n * interval - time.time()))
        await asyncio.gather(*tasks)


async def post(
    client: httpx.AsyncClient, api: str, events: list[dict[str, Any]], ledger: Ledger
) -> None:
    ids = [e["event_id"] for e in events]
    sent_at = time.time()
    with ledger.lock:
        for event_id in ids:
            ledger.sent[event_id] = sent_at
    started = time.perf_counter()
    try:
        response = await client.post(
            f"{api}/events/batch",
            headers={"Authorization": f"Bearer {KEY}"},
            json={"events": events},
        )
        status = response.status_code
        body: Any = (
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        accepted_ids = set(body.get("event_ids", [])) if status == 202 else set()
        if status == 503 and isinstance(body.get("detail"), dict):
            accepted_ids = set(body["detail"].get("accepted_event_ids", []))
        now = time.time()
        with ledger.lock:
            for event_id in ids:
                if event_id in accepted_ids:
                    ledger.accepted[event_id] = now
                else:
                    ledger.rejected[event_id] = str(status)
            ledger.responses.append(
                {"t": sent_at, "status": status, "ms": (time.perf_counter() - started) * 1000}
            )
    except httpx.HTTPError as exc:
        with ledger.lock:
            for event_id in ids:
                ledger.timed_out[event_id] = type(exc).__name__
            ledger.responses.append(
                {
                    "t": sent_at,
                    "status": type(exc).__name__,
                    "ms": (time.perf_counter() - started) * 1000,
                }
            )


class QueueWatch(threading.Thread):
    def __init__(self, sqs: str) -> None:
        super().__init__(daemon=True)
        self.client = boto3.client(
            "sqs",
            endpoint_url=sqs,
            region_name="us-east-1",
            aws_access_key_id="local",
            aws_secret_access_key="local",
        )
        self.queue_url, self.dlq_url = sqs + QUEUE_PATH, sqs + DLQ_PATH
        self.samples: list[dict[str, Any]] = []
        self.stop = threading.Event()

    def attrs(self, url: str) -> dict[str, int]:
        names = ["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"]
        a = self.client.get_queue_attributes(QueueUrl=url, AttributeNames=names)["Attributes"]
        return {"visible": int(a[names[0]]), "in_flight": int(a[names[1]])}

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                main, dlq = self.attrs(self.queue_url), self.attrs(self.dlq_url)
                self.samples.append(
                    {"t": time.time(), **main, "dlq": dlq["visible"] + dlq["in_flight"]}
                )
            except Exception as exc:
                self.samples.append({"t": time.time(), "error": str(exc)[:80]})
            self.stop.wait(1.0)

    def redrive_dlq(self) -> int:
        """Move every dead-lettered message back to the main queue (operator action)."""
        moved = 0
        while True:
            response = self.client.receive_message(
                QueueUrl=self.dlq_url, MaxNumberOfMessages=10, WaitTimeSeconds=1
            )
            messages = response.get("Messages", [])
            if not messages:
                return moved
            for message in messages:
                self.client.send_message(QueueUrl=self.queue_url, MessageBody=message["Body"])
                self.client.delete_message(
                    QueueUrl=self.dlq_url, ReceiptHandle=message["ReceiptHandle"]
                )
                moved += 1

    def peek_dlq_ids(self) -> list[str]:
        """Event ids currently in the DLQ. Each message is made visible again immediately, so a
        later redrive sees it (a first version left them invisible and broke the redrive)."""
        ids: list[str] = []
        seen: set[str] = set()
        handles: list[str] = []
        for _ in range(500):
            response = self.client.receive_message(
                QueueUrl=self.dlq_url,
                MaxNumberOfMessages=10,
                WaitTimeSeconds=1,
                VisibilityTimeout=60,
            )
            messages = response.get("Messages", [])
            if not messages:
                break
            for message in messages:
                handles.append(message["ReceiptHandle"])
                if message["MessageId"] not in seen:
                    seen.add(message["MessageId"])
                    ids.append(json.loads(message["Body"])["event"]["event_id"])
        for handle in handles:
            self.client.change_message_visibility(
                QueueUrl=self.dlq_url, ReceiptHandle=handle, VisibilityTimeout=0
            )
        return ids

    def drain_dlq_ids(self) -> list[str]:
        """Read (and delete) every DLQ message, returning the event ids it carried."""
        ids: list[str] = []
        while True:
            response = self.client.receive_message(
                QueueUrl=self.dlq_url, MaxNumberOfMessages=10, WaitTimeSeconds=1
            )
            messages = response.get("Messages", [])
            if not messages:
                return ids
            for message in messages:
                ids.append(json.loads(message["Body"])["event"]["event_id"])
                self.client.delete_message(
                    QueueUrl=self.dlq_url, ReceiptHandle=message["ReceiptHandle"]
                )


def persisted(db: str, run_id: str) -> dict[str, float]:
    for _ in range(30):
        try:
            with psycopg.connect(db, connect_timeout=3) as conn:
                rows = conn.execute(
                    "select event_id, extract(epoch from created_at) from telemetry_events "
                    "where payload::jsonb->>'run_id' = %s",
                    (run_id,),
                ).fetchall()
            return {r[0]: float(r[1]) for r in rows}
        except psycopg.OperationalError:
            time.sleep(1)
    raise RuntimeError("database unreachable for reconciliation")


def duplicate_rows(db: str) -> int:
    with psycopg.connect(db) as conn:
        return int(
            conn.execute(
                "select count(*) - count(distinct (project_id, event_id)) from telemetry_events"
            ).fetchone()[0]  # type: ignore[index]
        )


def clock_offset(db: str) -> float:
    with psycopg.connect(db) as conn:
        before = time.time()
        server = float(conn.execute("select extract(epoch from now())").fetchone()[0])  # type: ignore[index]
        return (before + time.time()) / 2 - server


def wait_drained(
    watch: QueueWatch, db: str, run_id: str, accepted: set[str], timeout: float
) -> float:
    """Seconds until every accepted id is persisted or dead-lettered and the queue is empty."""
    started = time.time()
    while time.time() - started < timeout:
        sample = watch.samples[-1] if watch.samples else {}
        if sample.get("visible") == 0 and sample.get("in_flight") == 0:
            done = set(persisted(db, run_id))
            if accepted <= done or (sample.get("dlq", 0) and len(accepted - done) <= sample["dlq"]):
                return time.time() - started
        time.sleep(1)
    return float("nan")


def worker_log_counts(since: str) -> dict[str, int]:
    """Counts from the worker's log (Python logging writes to stderr)."""
    result = subprocess.run(
        ["docker", "logs", "--since", since, container("worker")],
        capture_output=True,
        text=True,
        check=False,
    )
    text = result.stdout + result.stderr
    return {
        "duplicate_deliveries_absorbed": text.count("Duplicate delivery absorbed"),
        "transient_persistence_failures": text.count("Transient telemetry persistence failure"),
        "invalid_messages": text.count("Invalid telemetry message"),
        "worker_starts": text.count("Telemetry worker started"),
    }


def reconcile(
    ledger: Ledger, stored: dict[str, float], dlq_ids: list[str], queue_left: dict[str, Any]
) -> dict[str, Any]:
    sent, accepted = set(ledger.sent), set(ledger.accepted)
    rejected, timed_out = set(ledger.rejected), set(ledger.timed_out)
    persisted_ids, dlq = set(stored), set(dlq_ids)
    lost = accepted - persisted_ids - dlq
    return {
        "client_sent": len(sent),
        "api_accepted": len(accepted),
        "api_rejected": len(rejected),
        "api_rejected_by_status": dict(Counter(ledger.rejected.values())),
        "client_timed_out_or_unreachable": len(timed_out),
        "persisted": len(persisted_ids),
        "dead_lettered": len(dlq),
        "dead_lettered_and_also_persisted": len(dlq & persisted_ids),
        "queue_left_at_end": queue_left,
        "accepted_and_persisted": len(accepted & persisted_ids),
        "accepted_only_in_dlq": len((accepted & dlq) - persisted_ids),
        "accepted_lost": len(lost),
        "persisted_but_not_accepted": len(persisted_ids - accepted),
        "persisted_after_client_timeout": len(persisted_ids & timed_out),
        "persisted_after_rejection": len(persisted_ids & rejected),
        "unclassified_sent": len(sent - accepted - rejected - timed_out),
        "zero_accepted_event_loss_proven": not lost and not (accepted & dlq - persisted_ids),
    }


async def run_backlog_outage(args: argparse.Namespace) -> dict[str, Any]:
    """Accepted backlog meets a database outage: the worker's failure path and the DLQ."""
    run_id = uuid.uuid4().hex
    ledger = Ledger()
    watch = QueueWatch(args.sqs)
    watch.start()
    offset = clock_offset(args.db)
    log_since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    sh("docker", "stop", "-t", "5", container("worker"))
    await generate(args.api, run_id, args.rate, args.seconds, args.agents, args.batch, ledger)
    accepted = set(ledger.accepted)
    backlog_before_outage = watch.samples[-1] if watch.samples else {}
    db_down_at = time.time()
    sh("docker", "stop", "-t", "0", container("postgres"))
    sh("docker", "start", container("worker"))
    await asyncio.sleep(args.outage)
    sh("docker", "start", container("postgres"))
    db_up_at = time.time()
    # Let the worker drain what is still in the main queue.
    deadline = time.time() + args.drain_timeout
    while time.time() < deadline:
        last = watch.samples[-1] if watch.samples else {}
        if last.get("visible") == 0 and last.get("in_flight") == 0:
            break
        await asyncio.sleep(1)
    time.sleep(2)
    stored_before = persisted(args.db, run_id)
    dlq_ids = watch.peek_dlq_ids()
    before = reconcile(
        ledger,
        stored_before,
        dlq_ids,
        {k: watch.samples[-1].get(k) for k in ("visible", "in_flight")},
    )
    worker_log = worker_log_counts(log_since)
    redrive_started = time.time()
    moved = watch.redrive_dlq()
    deadline = time.time() + args.drain_timeout
    while time.time() < deadline and not accepted <= set(persisted(args.db, run_id)):
        await asyncio.sleep(1)
    redrive_s = time.time() - redrive_started
    stored_after = persisted(args.db, run_id)
    time.sleep(1.5)
    remaining_dlq = watch.drain_dlq_ids()
    after = reconcile(
        ledger,
        stored_after,
        remaining_dlq,
        {k: watch.samples[-1].get(k) for k in ("visible", "in_flight")},
    )
    watch.stop.set()
    lag = [stored_after[e] + offset - ledger.sent[e] for e in stored_after if e in ledger.sent]
    return {
        "scenario": "postgres-outage-with-backlog",
        "run_id": run_id,
        "parameters": {
            k: getattr(args, k) for k in ("rate", "seconds", "agents", "batch", "outage")
        },
        "queue_before_outage": backlog_before_outage,
        "db_outage_s": round(db_up_at - db_down_at, 2),
        "worker_log_during_outage_and_drain": worker_log,
        "before_redrive": before,
        "redriven_messages": moved,
        "redrive_to_full_persistence_s": round(redrive_s, 2),
        "after_redrive": after,
        "end_to_end_lag_s": percentiles(lag),
        "duplicate_rows_in_table": duplicate_rows(args.db),
    }


async def run_scenario(args: argparse.Namespace, scenario: str) -> dict[str, Any]:
    run_id = uuid.uuid4().hex
    ledger = Ledger()
    watch = QueueWatch(args.sqs)
    watch.start()
    offset = clock_offset(args.db)
    log_since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    events: dict[str, float] = {}
    probes: list[dict[str, Any]] = []

    async def inject() -> None:
        await asyncio.sleep(args.inject_at)
        if scenario == "worker-kill":
            events["fault_at"] = time.time()
            sh("docker", "kill", "--signal", "SIGKILL", container("worker"))
            await asyncio.sleep(1)
            events["worker_state_after_kill"] = sh(
                "docker", "inspect", "-f", "{{.State.Status}}", container("worker")
            )  # type: ignore[assignment]
            await asyncio.sleep(args.outage)
            sh("docker", "start", container("worker"))
            events["recovered_at"] = time.time()
        else:
            events["fault_at"] = time.time()
            sh("docker", "stop", "-t", "0", container("postgres"))
            # Authentication probe during the outage: is ingest available without the database?
            async with httpx.AsyncClient(timeout=5) as client:
                for kind, key in (("valid_key", KEY), ("invalid_key", "wrong-key")):
                    started = time.perf_counter()
                    try:
                        response = await client.post(
                            f"{args.api}/events/batch",
                            headers={"Authorization": f"Bearer {key}"},
                            json={"events": [event(run_id + "-probe", "probe", 0)]},
                        )
                        result: Any = response.status_code
                    except httpx.HTTPError as exc:
                        result = type(exc).__name__
                    probes.append(
                        {
                            "key": kind,
                            "result": result,
                            "ms": round((time.perf_counter() - started) * 1000, 1),
                        }
                    )
                health = await client.get(f"{args.api}/health")
                probes.append(
                    {"endpoint": "/health", "result": health.status_code, "body": health.text[:80]}
                )
            await asyncio.sleep(max(0.0, args.outage - 1))
            sh("docker", "start", container("postgres"))
            events["recovered_at"] = time.time()

    await asyncio.gather(
        generate(args.api, run_id, args.rate, args.seconds, args.agents, args.batch, ledger),
        inject(),
    )
    load_end = time.time()
    drain_s = wait_drained(watch, args.db, run_id, set(ledger.accepted), args.drain_timeout)
    stored = persisted(args.db, run_id)
    dlq_ids = watch.drain_dlq_ids()
    time.sleep(1.5)
    queue_left = {k: watch.samples[-1].get(k) for k in ("visible", "in_flight")}
    watch.stop.set()
    commits = sorted(t + offset for t in stored.values())
    after_recovery = [t for t in commits if t >= events.get("recovered_at", 0)]
    lag = [stored[e] + offset - ledger.sent[e] for e in stored if e in ledger.sent]
    statuses = Counter(str(r["status"]) for r in ledger.responses)
    during = [
        r for r in ledger.responses if events["fault_at"] <= r["t"] <= events.get("recovered_at", 0)
    ]
    report = {
        "scenario": scenario,
        "run_id": run_id,
        "parameters": {
            k: getattr(args, k)
            for k in ("rate", "seconds", "agents", "batch", "inject_at", "outage")
        },
        "fault_injected_at_s": round(events["fault_at"] - (load_end - args.seconds), 2),
        "outage_s": round(events.get("recovered_at", 0) - events["fault_at"], 2),
        "worker_state_after_kill": events.get("worker_state_after_kill"),
        "first_commit_after_recovery_s": round(after_recovery[0] - events["recovered_at"], 2)
        if after_recovery
        else None,
        "drain_after_load_end_s": round(drain_s, 2),
        "last_commit_after_load_end_s": round(commits[-1] - load_end, 2) if commits else None,
        "end_to_end_lag_s": percentiles(lag),
        "max_queue_backlog": max(
            (s.get("visible", 0) + s.get("in_flight", 0) for s in watch.samples), default=None
        ),
        "http_status_counts": dict(statuses),
        "http_status_during_outage": dict(Counter(str(r["status"]) for r in during)),
        "auth_probe_during_outage": probes,
        "worker_log": worker_log_counts(log_since),
        "duplicate_rows_in_table": duplicate_rows(args.db),
        "reconciliation": reconcile(ledger, stored, dlq_ids, queue_left),
    }
    return report


def reset_stack() -> None:
    """Destroy and recreate ONLY the disposable load-test project and its own volume."""
    subprocess.run([*COMPOSE, "down", "-v"], check=True, capture_output=True)
    subprocess.run([*COMPOSE, "up", "-d", "--build", "--wait"], check=True, capture_output=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="ARGUS failure injection")
    parser.add_argument(
        "scenario", choices=["worker-kill", "postgres-restart", "postgres-outage-backlog"]
    )
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--sqs", default=DEFAULT_SQS)
    parser.add_argument("--rate", type=float, default=50)
    parser.add_argument("--seconds", type=float, default=90)
    parser.add_argument("--agents", type=int, default=100)
    parser.add_argument("--batch", type=int, default=5)
    parser.add_argument("--inject-at", type=float, default=20)
    parser.add_argument("--outage", type=float, default=20)
    parser.add_argument("--drain-timeout", type=float, default=600)
    parser.add_argument("--no-reset", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.no_reset:
        reset_stack()
    if args.scenario == "postgres-outage-backlog":
        report = asyncio.run(run_backlog_outage(args))
    else:
        report = asyncio.run(run_scenario(args, args.scenario))
    report["executed_at"] = datetime.now(UTC).isoformat()
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / f"{args.scenario}.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
