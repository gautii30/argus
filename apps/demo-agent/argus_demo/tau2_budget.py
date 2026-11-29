"""Hard API budget enforcement and per-call cost ledger for tau-bench runs.

Every text-mode tau-bench LLM request (agent, user simulator and judges) goes through the single
``completion`` reference in ``tau2.utils.llm_utils``. The ledger wraps that reference, prices
each response from a pinned table, refuses calls past the hard cap, and refuses models it cannot
price. It also records blocked agent proposals, which are absent from official trajectories.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any

# USD per 1M tokens, standard tier, <272K context. Source: OpenAI API pricing page
# (developers.openai.com/api/docs/pricing), checked 2026-10-28.
PRICES_PER_MTOK: dict[str, dict[str, float]] = {
    "gpt-5.5": {"input": 5.00, "cached_input": 0.50, "output": 30.00},
    "gpt-5.4": {"input": 2.50, "cached_input": 0.25, "output": 15.00},
    "gpt-5.4-mini": {"input": 0.75, "cached_input": 0.075, "output": 4.50},
    "gpt-5.4-nano": {"input": 0.20, "cached_input": 0.02, "output": 1.25},
}
PRICES_SOURCE = "https://developers.openai.com/api/docs/pricing (standard tier, checked 2026-10-28)"
LONG_CONTEXT_TOKENS = 272_000
AGENT_TOOL_MARKER = "cancel_pending_order"


class BudgetExceeded(RuntimeError):
    pass


def price_key(model: str) -> str:
    """Map provider model ids such as ``openai/responses/gpt-5.4-mini-2026-03-17``."""
    name = model.rsplit("/", 1)[-1]
    for key in sorted(PRICES_PER_MTOK, key=len, reverse=True):
        if name == key or name.startswith(f"{key}-20"):
            return key
    raise BudgetExceeded(f"No pinned price for model {model!r}; refusing an unpriced call.")


def call_cost(model: str, prompt: int, cached: int, completion: int) -> float:
    price = PRICES_PER_MTOK[price_key(model)]
    if prompt > LONG_CONTEXT_TOKENS:
        raise BudgetExceeded("Long-context pricing is not supported by this ledger.")
    return (
        (prompt - cached) * price["input"]
        + cached * price["cached_input"]
        + completion * price["output"]
    ) / 1e6


def _usage_value(container: Any, name: str) -> int:
    if container is None:
        return 0
    value = container.get(name) if isinstance(container, dict) else getattr(container, name, 0)
    return int(value or 0)


@dataclass
class BudgetLedger:
    """Thread-safe cumulative ledger; one JSON line per provider call."""

    path: Path
    hard_cap_usd: float
    simulated: bool = False
    # Spend already recorded by earlier runs that share this cap (a multi-arm study's budget).
    prior_usd: float = 0.0
    spent_usd: float = 0.0
    calls: int = 0
    refused_calls: int = 0
    unit: str = "setup"

    def __post_init__(self) -> None:
        self._lock = Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def wrap(self, completion: Callable[..., Any]) -> Callable[..., Any]:
        def guarded(*args: Any, **kwargs: Any) -> Any:
            model = str(kwargs.get("model", args[0] if args else ""))
            with self._lock:
                if self.simulated and "mock_response" not in kwargs:
                    # A SIMULATED run records $0, so any unmocked call (an NL-assertion judge,
                    # for example) would be a paid call hidden in a free run: refuse it.
                    self.refused_calls += 1
                    raise BudgetExceeded(
                        f"SIMULATED run refused an unmocked provider call to {model!r}."
                    )
                if not self.simulated:
                    price_key(model)
                if self.total_usd >= self.hard_cap_usd:
                    self.refused_calls += 1
                    raise BudgetExceeded(
                        f"Hard cap ${self.hard_cap_usd:.2f} reached (recorded "
                        f"${self.spent_usd:.4f} + prior ${self.prior_usd:.4f}); call refused."
                    )
            started = time.perf_counter()
            response = completion(*args, **kwargs)
            self.record(model, kwargs.get("tools"), response, time.perf_counter() - started)
            return response

        guarded.argus_ledger = self  # type: ignore[attr-defined]  # lets runs verify the hook
        return guarded

    @property
    def total_usd(self) -> float:
        """This run's recorded spend plus prior spend under the same cap."""
        return self.prior_usd + self.spent_usd

    def record(self, model: str, tools: Any, response: Any, latency_s: float) -> None:
        usage = getattr(response, "usage", None)
        prompt = _usage_value(usage, "prompt_tokens")
        completion = _usage_value(usage, "completion_tokens")
        cached = _usage_value(getattr(usage, "prompt_tokens_details", None), "cached_tokens")
        reasoning = _usage_value(
            getattr(usage, "completion_tokens_details", None), "reasoning_tokens"
        )
        # Mocked responses carry invented usage; they are never billed.
        cost = 0.0 if self.simulated else call_cost(model, prompt, cached, completion)
        tool_names = {
            str(tool.get("function", {}).get("name", tool.get("name", "")))
            for tool in tools or []
            if isinstance(tool, dict)
        }
        record = {
            "recorded_at": datetime.now(UTC).isoformat(),
            "unit": self.unit,
            "model": model,
            "role": "agent" if AGENT_TOOL_MARKER in tool_names else "user_or_judge",
            "prompt_tokens": prompt,
            "cached_prompt_tokens": cached,
            "completion_tokens": completion,
            "reasoning_tokens": reasoning,
            "cost_usd": cost,
            "latency_s": round(latency_s, 4),
            "simulated": self.simulated,
        }
        with self._lock:
            self.spent_usd += cost
            self.calls += 1
            record["cumulative_usd"] = round(self.spent_usd, 6)
            with self.path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(record, sort_keys=True) + "\n")


def ledger_spend(path: Path) -> float:
    """Recorded spend in a saved ledger (every line counts, including simulated $0 lines)."""
    return sum(
        float(json.loads(line)["cost_usd"])
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


@contextmanager
def enforce_budget(ledger: BudgetLedger) -> Iterator[BudgetLedger]:
    from tau2.utils import llm_utils

    original = llm_utils.completion
    llm_utils.completion = ledger.wrap(original)
    try:
        yield ledger
    finally:
        llm_utils.completion = original


# Per-trial token assumptions calibrated from the official tau-bench Retail trajectories shipped
# in the pinned repository (data/tau2/results/final, 456 simulations per model). The o4-mini
# reasoning-agent file is used for agent output because the newer models also bill reasoning.
TRIAL_TOKENS = {
    "mean": {
        "agent_prompt": 65_726,
        "agent_output": 4_994,
        "user_prompt": 6_281,
        "user_output": 263,
    },
    "p95": {
        "agent_prompt": 119_423,
        "agent_output": 10_158,
        "user_prompt": 11_629,
        "user_output": 505,
    },
}
# The 2.0 user simulator reasons (``reasoning_effort=low``) and has a larger prompt than the
# 4.1-era files; guard ON adds recovery calls after blocks.
USER_PROMPT_FACTOR = 2.0
USER_REASONING_OUTPUT_TOKENS = 1_000
GUARD_RECOVERY_FACTOR = 1.15


def estimate_trial_cost(agent_model: str, user_model: str, profile: str) -> dict[str, float]:
    tokens = TRIAL_TOKENS[profile]
    agent = call_cost(agent_model, tokens["agent_prompt"], 0, tokens["agent_output"])
    user = call_cost(
        user_model,
        int(tokens["user_prompt"] * USER_PROMPT_FACTOR),
        0,
        tokens["user_output"] + USER_REASONING_OUTPUT_TOKENS,
    )
    return {"agent_usd": agent, "user_usd": user, "total_usd": agent + user}


def estimate_experiment(
    *, agent_model: str, user_model: str, tasks: int, trials: int, conditions: int = 2
) -> dict[str, Any]:
    """Cost estimate assuming no prompt-cache discount (conservative). Judges cost $0 only
    when the selected tasks have no NL assertions or communicate_info."""
    trials_total = tasks * trials * conditions
    profiles = {}
    for profile in ("mean", "p95"):
        trial = estimate_trial_cost(agent_model, user_model, profile)
        on_share = trials_total / 2
        total = (
            trial["total_usd"] * (trials_total - on_share)
            + (trial["agent_usd"] * GUARD_RECOVERY_FACTOR + trial["user_usd"]) * on_share
        )
        profiles[profile] = {
            "per_trial_usd": {key: round(value, 4) for key, value in trial.items()},
            "experiment_usd": round(total, 2),
        }
    return {
        "execution_status": "ESTIMATE_NO_MODEL_CALLS",
        "agent_model": agent_model,
        "user_model": user_model,
        "trials_total": trials_total,
        "prices_per_mtok": {
            key: PRICES_PER_MTOK[price_key(key)] for key in {agent_model, user_model}
        },
        "prices_source": PRICES_SOURCE,
        "assumptions": {
            "trial_tokens": TRIAL_TOKENS,
            "user_prompt_factor": USER_PROMPT_FACTOR,
            "user_reasoning_output_tokens": USER_REASONING_OUTPUT_TOKENS,
            "guard_on_recovery_factor": GUARD_RECOVERY_FACTOR,
            "prompt_cache_discount": "none assumed",
        },
        "mean_case": profiles["mean"],
        "p95_every_trial_case": profiles["p95"],
    }
