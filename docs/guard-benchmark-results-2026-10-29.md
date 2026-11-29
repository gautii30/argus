# Synchronous guard performance (2026-10-29)

**Status:** `MEASURED_LOCAL`; no LLM calls. This is separate from telemetry ingestion: the guard
decides each write synchronously **inside the agent process**, while telemetry is asynchronous.
Do not combine these numbers with ingest throughput.

- **Machine:** Apple Silicon host, Python 3.12.13; the guard runs on the host, not in Docker.
- **Policy:** `argus-tau2-retail-consent-v3`.
- **Cases:** built on the pinned Retail database (not pilot conversations).
- **Iterations:** 200 per case for the consent policy, 50 for the full guard.
- **Command:** `python -m argus_demo.guard_bench --iterations 200 --threads 8 --http-api http://localhost:18000`
- **Raw report:** `experiments/guard-bench/guard-bench-20261029T081717Z/guard-benchmark.json`.

## Per-decision latency

| Case | Decision (expected) | History | Consent only p50 / p95 / p99 (ms) | Full guard p50 / p95 / p99 (ms) |
|---|---|---:|---|---|
| approved single | ALLOW (ALLOW) | 5 | 0.04 / 0.04 / 0.05 | 38.0 / 107.3 / 109.6 |
| declined | BLOCK `CONSENT_DECLINED` (BLOCK) | 5 | 0.02 / 0.02 / 0.02 | 37.8 / 106.7 / 108.4 |
| ambiguous | BLOCK `CONSENT_AMBIGUOUS` (BLOCK) | 5 | 0.02 / 0.02 / 0.02 | 38.5 / 114.1 / 139.8 |
| batch, first action | ALLOW (ALLOW) | 5 | 0.04 / 0.04 / 0.06 | 39.3 / 121.0 / 132.5 |
| batch, second action | ALLOW (ALLOW) | 5 | 0.04 / 0.05 / 0.17 | 39.4 / 109.4 / 115.0 |
| return with unpresented payment | BLOCK `CONSENT_DETAILS_MISMATCH` (BLOCK) | 5 | 0.10 / 0.11 / 0.12 | 39.0 / 108.9 / 117.4 |
| long conversation | ALLOW (ALLOW) | 41 | 0.15 / 0.16 / 0.18 | 38.5 / 108.2 / 111.9 |
| other conversation, no approval | BLOCK `CONSENT_NOT_GIVEN` (BLOCK) | 5 | 0.02 / 0.02 / 0.02 | 37.9 / 106.3 / 109.6 |

**All 8 decisions matched expectations.** The consent policy costs microseconds. **About 38 ms
(p50) of each full decision is the official-precondition dry run**, which deep-copies the whole
Retail toolkit and database and calls the official tool on the copy.

## Concurrency and isolation

| Measure | Result |
|---|---:|
| Workload | 200 interleaved full-guard evaluations of all 8 cases, on 8 threads |
| Decisions differing from their sequential result | **0** |
| Latency p50 / p95 / p99 | 442 / 706 / 808 ms |
| Throughput | 17.5 decisions/s |

The guard keeps no state between calls: each decision is a pure function of its own conversation
and the database. The "other conversation, no approval" case stayed BLOCK even when interleaved
with the approved case for the same order. Throughput does **not** scale with threads, because
the deep copy is CPU-bound Python under the GIL: 8 threads did 17.5/s against about 26/s single
threaded.

## ARGUS API `POST /guard` (sandbox PolicyEngine)

200 sequential requests over HTTP to the disposable stack (PostgreSQL lookup, decision, audit row)
gave **p50 1.85 ms, p95 2.45 ms, p99 3.82 ms**, all HTTP 200, with
`BLOCK ORDER_NOT_CANCELLABLE` as expected.

## Bottleneck and options (not implemented)

The per-write cost is the toolkit deep copy. Options:
- validate preconditions with targeted read-only checks;
- copy only the touched records, or use copy-on-write;
- run the dry run in a process pool, for parallel agents in one process.

Each option must keep the property that the dry run cannot mutate the real database.
