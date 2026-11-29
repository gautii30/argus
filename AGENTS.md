# ARGUS engineering constraints

- Build and verify vertical slices; do not present placeholders or synthetic data as real outcomes.
- Offline deterministic runs must be labeled `SIMULATED`.
- Never require, log, or commit secrets. Live model calls require `OPENAI_API_KEY` from the environment.
- Runtime guards and asynchronous telemetry are separate reliability paths. Guard decisions fail closed for protected mutations; telemetry failure must not change a guard decision.
- Every retail mutation revalidates authorization and business invariants inside its database transaction, even when the guard is off.
- All mutations require an idempotency key. Tests must prove blocked calls have no side effects.
- Prefer PostgreSQL in development/production. SQLite is allowed only for fast isolated tests and the no-Docker deterministic demo.
- Do not deploy, push, publish, or make paid API calls without explicit approval.
- Use Ruff, mypy, pytest, and frontend type/build checks before checkpoints.

