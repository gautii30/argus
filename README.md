<div align="center">

# ARGUS

**AI Agent Reliability Control & Measurement Platform**

Observe · Control · Measure · Prove · Learn · Optimize

[Architecture](#architecture) · [Capabilities](#capabilities) · [Evaluation](#evaluation--engineering-evidence) · [Quickstart](#quickstart)

</div>

ARGUS is an engineering and applied research project for evaluating and controlling AI agents that invoke state-changing tools. It integrates synchronous policy enforcement, asynchronous execution telemetry, controlled experiments, and reviewed agent-improvement workflows in a single platform.

Its central question is: **Can we prevent unsafe actions before execution, measure the effect of an intervention, and release an improvement only when the evidence supports it?**

![ARGUS dashboard overview](docs/assets/overview.png)

## Capabilities

| Area | Implementation |
| --- | --- |
| Runtime control | Deterministic `ALLOW`, `BLOCK`, and `REQUIRE_REVIEW` decisions, with structured recovery feedback and transactional service-side validation. |
| Secure approvals | Project-scoped access, consent tied to the presented operation and authenticated customer, expiry, single use, and idempotency. |
| Observability | Authenticated batched telemetry, SQS-compatible queues, idempotent persistence, trace exploration, and a Next.js dashboard. |
| Evaluation | Matched guard-OFF/ON runs, official tau2-bench Retail integration, model-call spend limits, and explicit simulated versus measured provenance. |
| Judge calibration | Rogan–Gladen error adjustment, minimum sample coverage checks, and deterministic bootstrap confidence intervals. |
| Continuous improvement | Reviewed failure memory, versioned prompt candidates, held-out leakage checks, and evidence-gated release decisions. |
| Infrastructure | Docker Compose for local development, Terraform configurations and EC2 deployment tooling, load testing and failure-injection harnesses. |

## Architecture

```mermaid
flowchart LR
    A[AI agent] -->|Proposed mutation| G[Runtime policy guard]
    G -->|ALLOW| T[Retail tool boundary]
    G -->|BLOCK or REVIEW| A
    T -->|Transactional validation| P[(PostgreSQL)]
    A -.->|Buffered telemetry| API[FastAPI ingestion]
    API --> Q[ElasticMQ / SQS]
    Q --> W[Telemetry worker]
    W -->|Commit before acknowledgement| P
    P --> UI[Next.js dashboard]
```

The synchronous control path is independent of the asynchronous observability path. The tool boundary revalidates eligibility even when the guard is disabled. The worker handles at-least-once delivery using a unique `(project_id, event_id)` constraint and acknowledges messages only after persistence.

**Technology:** Python 3.12, FastAPI, SQLAlchemy, PostgreSQL, Alembic, ElasticMQ / AWS SQS, Next.js, TypeScript, Docker, Terraform, pytest and Playwright.

## Dashboard

| Trace Explorer | Runtime Guardrails |
| --- | --- |
| ![Trace explorer](docs/assets/trace-explorer.png) | ![Runtime guardrails](docs/assets/guardrails.png) |
| **Evaluation Lab** | **Improvement Studio** |
| ![Evaluation lab](docs/assets/evaluation-lab.png) | ![Improvement studio](docs/assets/improvement-studio.png) |

## Evaluation & engineering evidence

The project distinguishes deterministic simulation, measured model runs, and synthetic infrastructure load. These are historical development results, not fresh measurements of this publication snapshot or production guarantees.

| Experiment | Recorded result | Interpretation |
| --- | --- | --- |
| Deterministic retail sandbox | Unsafe proposals reaching the executor: **3 → 0** with the guard enabled | Four scenarios per arm; zero unsafe state transitions in both arms because service validation independently rejects invalid mutations. |
| tau2 Retail pilot | **11/15 OFF vs 12/15 ON** | Measured, small matched experiment; no demonstrated success improvement. The user simulator differs from the reference configuration. |
| tau2 V4 rerun | **62/123 OFF vs 61/123 ON**, McNemar p = 1.0 | No statistically demonstrated success-rate improvement in the recorded rerun. |
| Held-out prompt improvement study | `NOT_SHOWN_TO_HELP` | Candidate not promoted. |
| Synthetic telemetry load | Approximately **400 events/s** with 100 SDK agents | Single 2-vCPU Docker VM; not a production throughput claim. |
| Backend regression checkpoint | **393 passed, 4 xfailed** with PostgreSQL | Recorded in the development commit history; not a current CI status. |

### Technical reports

- [tau2 Retail integration and scoring boundaries](docs/tau2-retail.md)
- [Measured retail pilot](docs/tau2-retail-results-2026-10-28.md)
- [V4 controlled rerun](docs/tau2-v4-rerun-results-2026-10-31.md)
- [Held-out improvement study](docs/learn-heldout-results-2026-10-30.md)
- [Load testing](docs/loadtest-results-2026-10-29.md)
- [Failure injection](docs/failure-injection-results-2026-10-29.md)
- [Guard latency measurements](docs/guard-benchmark-results-2026-10-29.md)
- [Judge calibration results](docs/swe-judge-calibration/RESULTS.md)

Raw execution exports, local databases and private development notes are intentionally not included in this public snapshot. Some reports may refer to artifacts retained in the original research workspace.

## Quickstart

Prerequisites: Python 3.12+, `uv`, Node.js 22+, npm, Docker and the standalone `docker-compose` executable used by the Makefile. Use Python 3.12 or 3.13, as constrained by `pyproject.toml`.

```bash
git clone https://github.com/gautii30/argus.git
cd argus
make setup
```

Run the deterministic demo and matched experiment without an LLM API key:

```bash
ARGUS_PROJECT_API_KEY=argus_local_development_key_change_me make demo
ARGUS_PROJECT_API_KEY=argus_local_development_key_change_me make experiment
```

Start the local application stack:

```bash
make dev
```

| Service | Local address |
| --- | --- |
| Dashboard | http://localhost:3000 |
| FastAPI | http://localhost:8000 |
| Interactive API documentation | http://localhost:8000/docs |

Use the local-only project key configured in `.env.example` to access the dashboard. Do not reuse example credentials in a deployed environment. Stop the stack with `make down`.

The optional upstream benchmark setup downloads the pinned tau2-bench source/data. `make benchmark-smoke` uses scripted models; paid model runs require a separate explicit opt-in and API credentials.

### Quality checks

```bash
make test
make lint
make web-build
```

The test and lint targets also initialize the optional benchmark dependency. The PostgreSQL integration test configuration is described in the project test setup; some tests require a running database.

## Repository structure

```text
apps/
  api/            FastAPI services, policy, telemetry and evaluation
  worker/         Asynchronous telemetry processing
  demo-agent/     Agent sandbox, benchmarks and experiment harnesses
  web/            Next.js dashboard
packages/
  argus-sdk/      Python client and instrumentation
alembic/          Database migrations
deploy/           Deployment scripts
infra/            Docker and Terraform configurations
tests/            Automated tests
docs/             Selected technical reports and dashboard assets
```

## Engineering decisions & limitations

- Deterministic rules enforce objective ownership and transaction constraints instead of delegating them to an LLM.
- Runtime interventions are measured against an unchanged workload; interception is not automatically evidence of a prevented unsafe state transition.
- Prompt candidates must satisfy held-out and approval gates; a negative or inconclusive result is not promoted as a success.
- Calibration estimates require sufficient labeled class coverage and report uncertainty; synthetic labels are not evidence of real human calibration.
- This is a research and engineering prototype, not a production-ready security guarantee. Deployment configuration, credentials, authentication, operational controls and dependency security require environment-specific review.

## Author

**Gautam Saraf** · [GitHub](https://github.com/gautii30)
