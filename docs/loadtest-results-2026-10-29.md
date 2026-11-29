# Multi-agent telemetry load test (2026-10-29)

**Status:** `MEASURED_SYNTHETIC_TELEMETRY`. No LLM calls were made. The figures describe **this
machine and this single-instance stack**, not the maximum number of agents ARGUS supports.

## Setup

- **Machine:** Apple Silicon host (8 cores, 16 GiB). Docker runs in a Colima VM with **2 vCPU and
  4 GiB**, shared with the idle development stack.
- **Stack:** the disposable `infra/loadtest/docker-compose.yml` (project `argus-loadtest`, its own
  volume and ports), with 1 API (uvicorn, 1 process), 1 worker, ElasticMQ and PostgreSQL 16.
- **Load:** `python -m argus_demo.loadtest` simulates **100 agent identities**, each with its own
  real `argus_sdk.BufferedTelemetryEmitter` (flushes every 0.25 s, up to 50 events per batch).
  Each level runs for 60 s.
- **Latency definitions:**
  - *Ingest* is the HTTP time per batch request.
  - *End-to-end* runs from the client emit (which includes the SDK's up-to-250 ms buffering) to
    the database row, corrected by the measured host/database clock offset (−6 ms).
  - *Accept → commit* runs from the 202 response to the database row.
- **Reproduce:**
  ```bash
  docker-compose -p argus-loadtest -f infra/loadtest/docker-compose.yml up -d --build --wait
  PYTHONPATH=apps/demo-agent:packages/argus-sdk/src .venv/bin/python -m argus_demo.loadtest \
    --agents 100 --rates 10 50 100 200 400 800 --seconds 60 --output experiments/loadtest/<dir>
  ```

## Run 1 — the original code: collapse at 100 events/s (`loadtest-20261029T072658Z/`)

| Level | Accepted | HTTP errors | Persisted |
|---|---:|---:|---:|
| 10 events/s | 600 (10.0/s) | 0 | 600 |
| 50 events/s | 3,000 (50.0/s) | 0 | 3,000 |
| 100 events/s | **24 (0.4/s)** | **1,200** | 40 |

The API logged `QueuePool limit of size 5 overflow 10 reached` 240 times. After the load stopped,
**15 PostgreSQL sessions stayed `idle in transaction` for over 100 s** (stuck after the API-key
`SELECT`), and `/health` timed out. The API stayed wedged until it was restarted.

**Root cause:**
- The ingest endpoint obtained its session through a synchronous `yield` dependency and held it
  for the whole request, including the synchronous SQS publish. The pool is 5 + 10 connections.
- Under overload, all threadpool workers waited for connections. Clients timed out and
  disconnected, and the dependency teardown that would return the connection never ran, so
  every connection leaked.
- SDK retries amplified the overload.

**Fix:** ingestion authenticates with a short-lived session that is **closed before the
publish**, through a plain (non-generator) dependency. Regression test:
`test_ingest_holds_no_database_session_during_queue_publish`. It fails on the old code (one
session open during the publish) and passes on the fix.

## Run 2 — found an SDK shutdown loss (`loadtest-20261029T073413Z-run2/`)

With the API fixed, every level up to 400 events/s was accepted at target. But reconciliation
showed events missing on the client side:
- 44, 62 and 100 events (at 100, 200 and 400 events/s) were neither accepted nor counted as
  dropped by the SDK;
- 94 events were persisted that the client never saw accepted.

**Root cause:** `BufferedTelemetryEmitter.close()` cancelled the sender mid-request. The batch
was neither retried nor counted, so it was lost silently (sometimes after the server had already
accepted it).

**Fix:** a cancelled batch is re-queued and flushed by `close()`. A resend is safe because
persistence is idempotent by `event_id`. Regression test:
`test_sdk_close_does_not_lose_a_batch_cancelled_mid_send`, which fails without the fix.

## Run 3 — both fixes (final numbers, `loadtest-20261029T074137Z-run3/`)

| Target | Accepted/s | Ingest p50 / p95 / p99 (ms) | Events per request | End-to-end p50 / p95 / p99 (ms) | Accept → commit p95 (ms) | Max queue backlog | Drain after load end |
|---|---:|---|---:|---|---:|---:|---:|
| 10 | 10.0 | 30 / 61 / 77 | 1.0 | 182 / 298 / 321 | 10 | 2 | 0.02 s |
| 50 | 50.0 | 75 / 152 / 288 | 1.0 | 238 / 411 / 597 | 21 | 7 | 0.02 s |
| 100 | 100.0 | 170 / 295 / 449 | 1.0 | 359 / 556 / 647 | 39 | 21 | 0.22 s |
| 200 | 200.0 | 416 / 569 / 634 | 1.6 | 974 / 1,275 / 1,431 | 181 | 115 | 1.0 s |
| 400 | 398.9 | 464 / 685 / 916 | 3.5 | 1,266 / 1,962 / 2,270 | 647 | 394 | 1.4 s |
| 800 | 799.3 | 476 / 642 / 701 | 6.9 | **17,226 / 27,112 / 27,992** | **26,080** | **16,587** | **28.2 s** |

**Totals:**
- **93,600 events emitted, 93,600 accepted, 93,600 persisted.**
- 0 server errors, 0 SDK drops, 0 dead-lettered.
- The request "errors" at 200, 400 and 800 events/s (97, 97, 100) are in-flight sends cancelled
  at shutdown, at most one per agent. They were re-sent and accepted.

**Attribution and isolation:**
- all **100/100 agents** have exactly their own accepted events;
- 0 agents have foreign events;
- 0 rows have an identity mismatch;
- 1 project.

**Idempotency:** re-sending 500 already-persisted events (all accepted by the API) created
**0 new rows**, and the table has 0 duplicate rows.

**Resources (docker stats; 100% = one vCPU):**

| Level | API CPU mean | Worker CPU mean | PostgreSQL CPU mean |
|---|---:|---:|---:|
| 100 events/s | 28% | 15% | 12% |
| 400 events/s | 24% | 44% | 12% |
| 800 events/s | 22% | 54% | 12% |

Memory stayed under 120 MiB for every container.

## Bottlenecks (measured)

1. **API request rate.**
   - Accepted *requests* level off at about **115–130 requests/s** from 200 events/s upward, at
     only ~25% CPU.
   - Each request does a database API-key lookup (which scans projects) and a synchronous boto3
     SQS publish inside a 40-thread pool, so it is I/O and thread bound, not CPU bound.
   - The SDK compensates by batching, so *events* per second keep rising.
2. **Worker.** This is the end-to-end limit.
   - It is single-threaded, with one transaction per event and up to 10 messages per receive.
   - At 800 events/s it fell behind: average persistence was about 540 events/s
     (48,000 events by 88 s), and the backlog grew to 16.6k.
3. **The SDK opens a new HTTP client per batch.** Its cost was not isolated in this test.

## Conclusion for this machine

- **Up to about 400 events/s across 100 agents**: sustained end to end, with a bounded backlog,
  a drain under 1.5 s, and end-to-end p95 of about 2.0 s.
- **At 800 events/s**: ingestion still accepts every event, but persistence lags by tens of
  seconds. The likely next steps are worker concurrency or batch commits, and a non-blocking
  publish with cached key lookup in the API. None of these has been implemented or measured.
