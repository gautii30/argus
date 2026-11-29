# Crash recovery and failure injection (2026-10-29)

**Status:** `MEASURED_SYNTHETIC_TELEMETRY`; no LLM calls. Each scenario ran on a **freshly reset
disposable stack**: `docker-compose -p argus-loadtest -f infra/loadtest/docker-compose.yml`,
reset with `down -v`, which removes only that project's own volume. The development stack and its
`argus_postgres_data` volume were never touched.

- **Load:** 100 agent identities at 50 events/s, 5 events per request, well inside measured
  capacity, so any failure comes from the fault and not from overload.
- **Accounting:** every client-generated event id is reconciled into accepted, rejected, timed
  out, persisted, dead-lettered and still-queued.
- **Harness:** `python -m argus_demo.chaos <scenario>`.
- **Raw reports:** `experiments/chaos/chaos-20261029T075544Z/`.

## Scenario A — worker SIGKILL during processing (`worker-kill.json`)

The worker received SIGKILL at t=20 s. One second later Docker showed it `exited`: the
`unless-stopped` policy did not restart a manually killed container. It was started again 21.4 s
after the kill.

| Measure | Result |
|---|---:|
| Client sent / API accepted / rejected / timed out | 4,500 / 4,500 / 0 / 0 |
| Persisted / dead-lettered / left in queue | **4,500** / 0 / 0 |
| Accepted but lost | **0** (zero accepted-event loss proven) |
| Peak queue backlog | 1,060 messages |
| First commit after restart | 0.51 s |
| Backlog drained | before the load ended |
| End-to-end lag p50 / p95 / max | 0.02 / 17.9 / 22.9 s |
| Duplicate deliveries absorbed / duplicate rows | 0 / 0 |

The kill did not land between a commit and its delete, so no redelivery of an already-committed
event occurred in this run. *Delete only after commit* is shown by the code path and by unit
tests: `test_worker_survives_queue_outage_and_deletes_only_processed` and
`test_worker_process_reports_failure_when_commit_fails`. If that window were hit, the redelivery
would be absorbed by the `(project_id, event_id)` unique constraint (now logged).

## Scenario B — PostgreSQL stopped during load, requests continue (`postgres-restart.json`)

PostgreSQL was stopped at t=20 s for 19.6 s while the client kept sending.

| Measure | Result |
|---|---:|
| Client sent / API accepted / rejected (HTTP 500) / timed out | 4,500 / 3,515 / **985** / 0 |
| HTTP status during the outage | **500 for all 194 requests** |
| Persisted / dead-lettered / accepted but lost | 3,515 / 0 / **0** |
| First commit after PostgreSQL returned | 0.15 s |

### Authentication creates a database dependency in the ingestion path (verified)

- **Code:** `security.authenticate_project` loads projects from PostgreSQL and compares key
  hashes on every request.
- **Probes inside the outage:**
  - a **valid** key got HTTP **500** (192 ms);
  - an **invalid** key got a dropped connection (`RemoteProtocolError`);
  - `/health` returned **500**, because it also queries the database.
- **Consequence:** while PostgreSQL is down, **ingestion is unavailable even though the queue is
  healthy.** Events are rejected, not buffered. The behaviour is **fail-closed**: no event was
  accepted without verified credentials. Clients must keep and retry, and the SDK's retry buffer
  does this, up to its bound.

## Scenario C — accepted backlog meets a database outage (`postgres-outage-backlog.json`)

The worker was stopped and 1,500 events were accepted and queued. PostgreSQL was then stopped
**for 50.5 s** and the worker started. After PostgreSQL returned, the dead-letter queue was
redriven.

| Measure | Result |
|---|---:|
| Accepted (queued before the outage) | 1,500 |
| Worker persistence failures during the outage | 4,499 (about 3 attempts per message) |
| **After the outage, before redrive**: persisted / in DLQ | **0 / 1,500** |
| Redriven messages | 1,500 |
| **After redrive**: persisted / in DLQ / lost | **1,500 / 0 / 0** (zero loss proven) |
| Redrive to full persistence | 4.7 s |
| End-to-end lag of these events | 75–88 s |
| Duplicate rows | 0 |

**Finding:** with a 10 s visibility timeout, `maxReceiveCount = 3`, and a worker that keeps
consuming while the database is down, **an outage longer than about 30 s moves the entire
backlog to the DLQ.** Nothing was lost, but nothing persisted until an operator redrove the DLQ.
Without a redrive, the "accepted" events would remain unpersisted.

A first attempt of this scenario had a harness bug: my DLQ peek left messages invisible, so the
redrive moved 0. It is kept as `postgres-outage-backlog.attempt1-harness-bug.json` and must not be
cited.

## Guarantees, stated precisely

- **Delivery:** at least once from queue to database. The worker deletes only after commit, and
  the `(project_id, event_id)` unique constraint makes persistence idempotent.
- **Accepted events:** across these three scenarios, every accepted event ended up persisted;
  in scenario C, only after a DLQ redrive.
- **Not guaranteed:** availability of ingestion during a PostgreSQL outage. Requests fail with
  500, and the client must retain and retry.
- **Not implemented:** automatic redrive. Scenario C needed the operator step.

## Recommendations (not implemented)

1. **Worker backpressure for database outages.** Stop receiving, or extend message visibility,
   while the database is unreachable (a circuit breaker), instead of spending receive attempts.
   Alternatively raise `maxReceiveCount` or the visibility timeout for transient failures, and
   alert on DLQ depth. Keep the DLQ for genuinely poison messages.
2. **Authentication cache to decouple ingest from the database**, without weakening security:
   - cache only *successful* key-hash → project lookups, keyed by the hash, never the raw key;
   - keep a short TTL, for example 60 s. The TTL is the window in which a revoked key could still
     be accepted, so make revocation also publish an invalidation;
   - **fail closed on a cache miss** while the database is down, so new or unknown keys are still
     rejected;
   - negative results are not cached long, so a newly created key works promptly.

   The trade-off: brief stale acceptance after revocation, in exchange for ingest staying up
   during short outages. That decision belongs to the owner and should not be made silently.
3. **Use a key identifier lookup instead of scanning projects**, together with item 2.
4. **Return 503 with `Retry-After`** for database unavailability, instead of an unhandled 500, so
   clients can tell an outage from a bug.
