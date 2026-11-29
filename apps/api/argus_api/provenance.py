"""Where a telemetry event or guard decision came from, so populations are never mixed.

- ``SIMULATED``: synthetic test activity (scripted demo, staging verification, load/chaos tools).
- ``LIVE``: the client explicitly declared real agent traffic. It is client-reported and not
  independently verified; the label only keeps it apart from known synthetic activity.
- ``UNLABELED``: neither; legacy rows or clients that declare nothing. Counted, never rated.

Anything flagged as simulated anywhere is SIMULATED, even if the client also says LIVE.
Rates are computed per population and only from at least ``MIN_RATE_SAMPLE`` observations.
"""

from __future__ import annotations

from typing import Any, Literal

Provenance = Literal["SIMULATED", "LIVE", "UNLABELED"]
SIMULATED: Provenance = "SIMULATED"
LIVE: Provenance = "LIVE"
UNLABELED: Provenance = "UNLABELED"
RATED_POPULATIONS: tuple[Provenance, ...] = (SIMULATED, LIVE)
MIN_RATE_SAMPLE = 10


def resolve(declared: str | None, payload: dict[str, Any] | None = None) -> Provenance:
    """Resolve the provenance of one record from the client's declaration and raw payload."""
    if declared == SIMULATED or (payload or {}).get("simulation") == "SIMULATED":
        return SIMULATED
    if declared == LIVE:
        return LIVE
    return UNLABELED


def rate(numerator: int, denominator: int) -> dict[str, Any]:
    """A rate with its population size; ``None`` with a reason when the sample is too small."""
    if denominator < MIN_RATE_SAMPLE:
        return {
            "value": None,
            "numerator": numerator,
            "denominator": denominator,
            "status": "NOT_MEASURED" if denominator == 0 else "INSUFFICIENT_SAMPLE",
        }
    return {
        "value": numerator / denominator,
        "numerator": numerator,
        "denominator": denominator,
        "status": "MEASURED",
    }
