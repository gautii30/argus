"""Multi-agent telemetry load test against a running ARGUS stack (synthetic events only).

Each simulated agent owns a real ``argus_sdk.BufferedTelemetryEmitter`` and emits events at
its share of the target rate. Events travel the production path: SDK -> FastAPI
``/events/batch`` -> SQS-compatible queue -> worker -> PostgreSQL. No LLM is called.

Measured per level:
- accepted throughput;
- HTTP ingestion latency per batch request;
- end-to-end persistence latency (client emit to database row);
- drain time after load stops;
- queue backlog over time;
- container CPU and memory;
- errors and dropped events.

After the levels, per-agent attribution and idempotent persistence are verified from the
database. Intended for the disposable stack in ``infra/loadtest/docker-compose.yml``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import subprocess
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3  # type: ignore[import-untyped]
import httpx
import psycopg
from argus_sdk.instrumentation import BufferedTelemetryEmitter

DEFAULT_API = "http://localhost:18000"
DEFAULT_DB = "postgresql://argus:argus_local_only@localhost:15432/argus"
DEFAULT_SQS = "http://localhost:19324"
QUEUE_PATH = "/000000000000/argus-events"
DLQ_PATH = "/000000000000/argus-events-dlq"
CONTAINERS = ("api", "worker", "postgres", "elasticmq")


def percentiles(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"n": 0, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(values)

    def q(fraction: float) -> float:
        position = (len(ordered) - 1) * fraction
        low, high = int(position), min(int(position) + 1, len(ordered) - 1)
        return ordered[low] + (ordered[high] - ordered[low]) * (position - low)

    return {
        "n": len(ordered),
        "p50": round(q(0.50), 2),
        "p95": round(q(0.95), 2),
        "p99": round(q(0.99), 2),
        "max": round(ordered[-1], 2),
    }


@dataclass
class Recorder:
    requests: list[dict[str, Any]] = field(default_factory=list)
    accepted: dict[str, float] = field(default_factory=dict)  # event_id -> accepted wall time
    sent_by_agent: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    lock: threading.Lock = field(default_factory=threading.Lock)


class InstrumentedEmitter(BufferedTelemetryEmitter):
    """The real SDK emitter; only the send is timed and recorded."""

    def __init__(self, api_url: str, api_key: str, recorder: Recorder) -> None:
        super().__init__(api_url, api_key, max_buffer=1_000, batch_size=50)
        self.recorder = recorder

    async def _send(self, batch: list[dict[str, Any]]) -> None:
        started = time.perf_counter()
        status: int | None = None
        error: str | None = None
        try:
            await super()._send(batch)
            status = 202
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise
        except httpx.HTTPError as exc:
            error = type(exc).__name__
            raise
        except asyncio.CancelledError:
            # close() cancelled an in-flight send; the SDK re-queues and resends the batch.
            error = "CancelledError"
            raise
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            with self.recorder.lock:
                self.recorder.requests.append(
                    {"ms": elapsed_ms, "events": len(batch), "status": status, "error": error}
                )
                if status == 202:
                    now = time.time()
                    for event in batch:
                        self.recorder.accepted[event["event_id"]] = now


def make_event(run_id: str, level: str, agent: str, seq: int) -> dict[str, Any]:
    now = time.time()
    return {
        "event_id": uuid.uuid4().hex,
        "trace_id": f"{run_id[:8]}-{agent}",
        "event_type": "loadtest.step",
        "agent_version": agent,
        "prompt_version": "loadtest-v1",
        "payload": {
            "run_id": run_id,
            "level": level,
            "agent_id": agent,
            "seq": seq,
            "client_sent_at": now,
        },
        "duration_ms": random.randint(1, 50),
        "task_success": None,
        "provenance": "SIMULATED",
        "occurred_at": datetime.fromtimestamp(now, UTC).isoformat(),
    }


class Sampler(threading.Thread):
    """Samples queue backlog (1 s) and container CPU/memory (``docker stats``)."""

    def __init__(self, sqs_url: str, project: str) -> None:
        super().__init__(daemon=True)
        self.sqs = boto3.client(
            "sqs",
            endpoint_url=sqs_url,
            region_name="us-east-1",
            aws_access_key_id="local",
            aws_secret_access_key="local",
        )
        self.queue_url = sqs_url + QUEUE_PATH
        self.dlq_url = sqs_url + DLQ_PATH
        self.project = project
        self.queue: list[dict[str, Any]] = []
        self.stats: list[dict[str, Any]] = []
        self.stop_event = threading.Event()
        self.label = "idle"

    def backlog(self) -> dict[str, int]:
        names = ["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"]
        main = self.sqs.get_queue_attributes(QueueUrl=self.queue_url, AttributeNames=names)
        dlq = self.sqs.get_queue_attributes(QueueUrl=self.dlq_url, AttributeNames=names[:1])
        return {
            "visible": int(main["Attributes"]["ApproximateNumberOfMessages"]),
            "in_flight": int(main["Attributes"]["ApproximateNumberOfMessagesNotVisible"]),
            "dlq": int(dlq["Attributes"]["ApproximateNumberOfMessages"]),
        }

    def run(self) -> None:
        stats_thread = threading.Thread(target=self._stats_loop, daemon=True)
        stats_thread.start()
        while not self.stop_event.is_set():
            try:
                self.queue.append({"t": time.time(), "label": self.label, **self.backlog()})
            except Exception as exc:  # sampling must not stop the test
                self.queue.append({"t": time.time(), "label": self.label, "error": str(exc)[:80]})
            self.stop_event.wait(1.0)

    def _stats_loop(self) -> None:
        names = [f"{self.project}-{c}-1" for c in CONTAINERS]
        while not self.stop_event.is_set():
            result = subprocess.run(
                ["docker", "stats", "--no-stream", "--format", "{{json .}}", *names],
                capture_output=True,
                text=True,
                check=False,
            )
            t = time.time()
            for line in result.stdout.splitlines():
                row = json.loads(line)
                self.stats.append(
                    {
                        "t": t,
                        "label": self.label,
                        "container": row["Name"]
                        .removeprefix(f"{self.project}-")
                        .removesuffix("-1"),
                        "cpu_pct": float(row["CPUPerc"].rstrip("%") or 0),
                        "mem": row["MemUsage"].split(" / ")[0],
                    }
                )


async def run_level(
    api: str,
    key: str,
    run_id: str,
    level_name: str,
    rate: float,
    agents: int,
    seconds: float,
    recorder: Recorder,
) -> dict[str, Any]:
    emitters = [InstrumentedEmitter(api, key, recorder) for _ in range(agents)]
    for emitter in emitters:
        emitter.start()
    per_agent_interval = agents / rate
    start = time.time()
    end = start + seconds
    emitted = 0

    async def agent_loop(index: int, emitter: InstrumentedEmitter) -> None:
        nonlocal emitted
        agent = f"lt-agent-{index:03d}"
        next_at = start + random.random() * per_agent_interval
        seq = 0
        while next_at < end:
            await asyncio.sleep(max(0.0, next_at - time.time()))
            event = make_event(run_id, level_name, agent, seq)
            if emitter.emit(event):
                with recorder.lock:
                    recorder.sent_by_agent[agent].add(event["event_id"])
                emitted += 1
            seq += 1
            next_at += per_agent_interval

    await asyncio.gather(*(agent_loop(i, e) for i, e in enumerate(emitters)))
    load_end = time.time()
    await asyncio.gather(*(e.close() for e in emitters))
    flushed = time.time()
    return {
        "level": level_name,
        "target_eps": rate,
        "agents": agents,
        "duration_s": round(load_end - start, 2),
        "emitted": emitted,
        "flush_after_load_s": round(flushed - load_end, 2),
        "load_start": start,
        "load_end": load_end,
        "sdk_dropped_events": sum(e.dropped_events for e in emitters),
        "sdk_failed_sends": sum(e.failed_sends for e in emitters),
    }


def clock_offset(db: str) -> float:
    """Seconds to add to database-clock times to express them on the host clock."""
    with psycopg.connect(db) as conn:
        before = time.time()
        server = float(conn.execute("select extract(epoch from now())").fetchone()[0])  # type: ignore[index]
        after = time.time()
    return (before + after) / 2 - server


def wait_for_persistence(
    db: str, run_id: str, level: str, expected: int, timeout: float
) -> tuple[int, float]:
    started = time.time()
    count = 0
    with psycopg.connect(db) as conn:
        while time.time() - started < timeout:
            count = int(
                conn.execute(
                    "select count(*) from telemetry_events where payload::jsonb->>'run_id' = %s "
                    "and payload::jsonb->>'level' = %s",
                    (run_id, level),
                ).fetchone()[0]  # type: ignore[index]
            )
            if count >= expected:
                break
            time.sleep(0.5)
    return count, time.time() - started


def persistence_latencies(
    db: str, run_id: str, level: str, offset: float, accepted: dict[str, float]
) -> dict[str, Any]:
    with psycopg.connect(db) as conn:
        rows = conn.execute(
            "select event_id, extract(epoch from created_at), "
            "(payload::jsonb->>'client_sent_at')::float8 from telemetry_events "
            "where payload::jsonb->>'run_id' = %s and payload::jsonb->>'level' = %s",
            (run_id, level),
        ).fetchall()
    end_to_end = [(float(created) + offset - sent) * 1000 for _, created, sent in rows]
    after_accept = [
        (float(created) + offset - accepted[event_id]) * 1000
        for event_id, created, _ in rows
        if event_id in accepted
    ]
    last_commit = max((float(created) + offset for _, created, _ in rows), default=None)
    return {
        "end_to_end_ms": percentiles(end_to_end),
        "accept_to_commit_ms": percentiles(after_accept),
        "last_commit_host_time": last_commit,
    }


def verify_attribution(db: str, run_id: str, recorder: Recorder) -> dict[str, Any]:
    with psycopg.connect(db) as conn:
        rows = conn.execute(
            "select event_id, agent_version, payload::jsonb->>'agent_id', trace_id, project_id "
            "from telemetry_events where payload::jsonb->>'run_id' = %s",
            (run_id,),
        ).fetchall()
        duplicates = int(
            conn.execute(
                "select count(*) - count(distinct (project_id, event_id)) from telemetry_events"
            ).fetchone()[0]  # type: ignore[index]
        )
    persisted_by_agent: dict[str, set[str]] = defaultdict(set)
    mismatched = 0
    for event_id, agent_version, agent_id, trace_id, _project in rows:
        persisted_by_agent[agent_version].add(event_id)
        if agent_version != agent_id or not trace_id.endswith(agent_version):
            mismatched += 1
    accepted_ids = set(recorder.accepted)
    persisted_ids = {r[0] for r in rows}
    agents_exact = sum(
        persisted_by_agent.get(agent, set()) == (ids & accepted_ids)
        for agent, ids in recorder.sent_by_agent.items()
    )
    cross = sum(
        bool(persisted_by_agent.get(agent, set()) - recorder.sent_by_agent.get(agent, set()))
        for agent in persisted_by_agent
    )
    return {
        "agents": len(recorder.sent_by_agent),
        "agents_with_exact_persisted_set": agents_exact,
        "agents_with_foreign_events": cross,
        "rows_with_identity_mismatch": mismatched,
        "accepted_events": len(accepted_ids),
        "persisted_events": len(persisted_ids),
        "accepted_not_persisted": len(accepted_ids - persisted_ids),
        "persisted_not_accepted": len(persisted_ids - accepted_ids),
        "duplicate_rows_in_table": duplicates,
        "distinct_projects": len({r[4] for r in rows}),
    }


def idempotency_check(
    api: str, key: str, db: str, run_id: str, recorder: Recorder, sample: int = 500
) -> dict[str, Any]:
    """Re-send already persisted events with the same ids; the row count must not change."""
    with psycopg.connect(db) as conn:
        rows = conn.execute(
            "select event_id, trace_id, event_type, agent_version, prompt_version, payload::text, "
            "duration_ms, occurred_at from telemetry_events where payload::jsonb->>'run_id' = %s "
            "order by event_id limit %s",
            (run_id, sample),
        ).fetchall()
        before = int(conn.execute("select count(*) from telemetry_events").fetchone()[0])  # type: ignore[index]
    events = [
        {
            "event_id": r[0],
            "trace_id": r[1],
            "event_type": r[2],
            "agent_version": r[3],
            "prompt_version": r[4],
            "payload": json.loads(r[5]),
            "duration_ms": r[6],
            "task_success": None,
            "occurred_at": r[7].isoformat(),
        }
        for r in rows
    ]
    accepted = 0
    with httpx.Client(timeout=10) as client:
        for offset in range(0, len(events), 50):
            response = client.post(
                f"{api}/events/batch",
                headers={"Authorization": f"Bearer {key}"},
                json={"events": events[offset : offset + 50]},
            )
            response.raise_for_status()
            accepted += response.json()["accepted"]
    time.sleep(15)  # worker drains duplicates; persistence rejects them by unique constraint
    with psycopg.connect(db) as conn:
        after = int(conn.execute("select count(*) from telemetry_events").fetchone()[0])  # type: ignore[index]
    return {
        "resent_events": len(events),
        "resend_accepted_by_api": accepted,
        "rows_before": before,
        "rows_after": after,
        "new_rows_from_duplicates": after - before,
    }


def summarize_window(sampler: Sampler, label: str) -> dict[str, Any]:
    queue = [s for s in sampler.queue if s.get("label") == label and "visible" in s]
    stats = [s for s in sampler.stats if s.get("label") == label]
    by_container: dict[str, list[float]] = defaultdict(list)
    mem: dict[str, str] = {}
    for row in stats:
        by_container[row["container"]].append(row["cpu_pct"])
        mem[row["container"]] = row["mem"]
    return {
        "queue_visible_max": max((s["visible"] for s in queue), default=None),
        "queue_visible_last": queue[-1]["visible"] if queue else None,
        "queue_in_flight_max": max((s["in_flight"] for s in queue), default=None),
        "dlq_max": max((s["dlq"] for s in queue), default=None),
        "cpu_pct_mean": {c: round(statistics.mean(v), 1) for c, v in by_container.items()},
        "cpu_pct_max": {c: round(max(v), 1) for c, v in by_container.items()},
        "mem_last": mem,
        "samples": {"queue": len(queue), "docker_stats": len(stats)},
    }


async def main_async(args: argparse.Namespace) -> dict[str, Any]:
    run_id = uuid.uuid4().hex
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    sampler = Sampler(args.sqs, args.project)
    sampler.start()
    offset = clock_offset(args.db)
    levels = []
    recorder = Recorder()
    for rate in args.rates:
        name = f"{int(rate)}eps"
        sampler.label = f"load:{name}"
        before_requests = len(recorder.requests)
        result = await run_level(
            args.api, args.key, run_id, name, rate, args.agents, args.seconds, recorder
        )
        sampler.label = f"drain:{name}"
        level_ids = {e for ids in recorder.sent_by_agent.values() for e in ids}  # all levels so far
        accepted_this = sum(
            r["events"] for r in recorder.requests[before_requests:] if r["status"] == 202
        )
        persisted, drain_wait = wait_for_persistence(
            args.db, run_id, name, accepted_this, args.drain_timeout
        )
        latency = persistence_latencies(args.db, run_id, name, offset, recorder.accepted)
        requests = recorder.requests[before_requests:]
        result.update(
            {
                "http_requests": len(requests),
                "http_errors": sum(1 for r in requests if r["status"] != 202),
                "http_error_kinds": sorted(
                    {str(r["status"] or r["error"]) for r in requests if r["status"] != 202}
                ),
                "accepted_events": accepted_this,
                "accepted_eps": round(accepted_this / result["duration_s"], 2),
                "ingest_request_ms": percentiles([r["ms"] for r in requests]),
                "events_per_request_mean": round(statistics.mean(r["events"] for r in requests), 2)
                if requests
                else None,
                "persisted_events": persisted,
                "drain_wait_after_flush_s": round(drain_wait, 2),
                "drain_time_after_load_end_s": (
                    round(latency["last_commit_host_time"] - result["load_end"], 2)
                    if latency["last_commit_host_time"]
                    else None
                ),
                "persistence": {k: v for k, v in latency.items() if k != "last_commit_host_time"},
                "load_window": summarize_window(sampler, f"load:{name}"),
                "drain_window": summarize_window(sampler, f"drain:{name}"),
            }
        )
        result.pop("load_start")
        result.pop("load_end")
        levels.append(result)
        print(
            json.dumps(
                {
                    k: result[k]
                    for k in (
                        "level",
                        "accepted_eps",
                        "http_errors",
                        "persisted_events",
                        "accepted_events",
                    )
                }
            )
        )
        del level_ids
        time.sleep(args.pause)
    sampler.label = "verify"
    attribution = verify_attribution(args.db, run_id, recorder)
    idempotency = idempotency_check(args.api, args.key, args.db, run_id, recorder)
    sampler.stop_event.set()
    report = {
        "execution_status": "MEASURED_SYNTHETIC_TELEMETRY (no LLM calls)",
        "run_id": run_id,
        "started_at": datetime.now(UTC).isoformat(),
        "machine": {
            "host": "Apple Silicon, 8 CPU cores, 16 GiB",
            "docker_vm": "Colima, 2 vCPU, 4 GiB (shared with the idle development stack)",
            "stack": "infra/loadtest/docker-compose.yml: 1 API (uvicorn, 1 process), 1 worker, "
            "ElasticMQ, PostgreSQL 16",
            "load_generator": "host process, asyncio, one argus_sdk BufferedTelemetryEmitter "
            "per agent",
        },
        "clock_offset_host_minus_db_s": round(offset, 4),
        "levels": levels,
        "attribution": attribution,
        "idempotency": idempotency,
    }
    (out / "loadtest-report.json").write_text(json.dumps(report, indent=2) + "\n")
    (out / "queue-samples.json").write_text(json.dumps(sampler.queue) + "\n")
    (out / "docker-stats-samples.json").write_text(json.dumps(sampler.stats) + "\n")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="ARGUS multi-agent telemetry load test")
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--sqs", default=DEFAULT_SQS)
    parser.add_argument("--project", default="argus-loadtest")
    parser.add_argument("--key", default="argus_local_development_key_change_me")
    parser.add_argument("--agents", type=int, default=100)
    parser.add_argument("--rates", type=float, nargs="+", default=[10, 50, 100])
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--pause", type=float, default=5)
    parser.add_argument("--drain-timeout", type=float, default=600)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = asyncio.run(main_async(args))
    print(
        json.dumps(
            {
                "levels": [
                    {k: lv[k] for k in ("level", "accepted_eps", "drain_time_after_load_end_s")}
                    for lv in report["levels"]
                ],
                "attribution": report["attribution"],
                "idempotency": report["idempotency"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
