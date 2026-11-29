"""Free coverage audit: cross-checked against the pinned benchmark's own subset metadata."""

from __future__ import annotations

from collections import Counter

import pytest
from argus_demo.tau2_coverage import (
    RETAIL,
    budget,
    heldout_draw,
    load_registry,
    write_profile,
)

pytestmark = pytest.mark.skipif(not RETAIL.exists(), reason="pinned tau2 data not present")


def test_write_profiles_reproduce_the_official_retail_50_strata() -> None:
    registry = load_registry()
    tasks = {str(task["id"]): task for task in registry["tasks"]}
    canonical = [str(task) for task in registry["subset"]["task_ids"]]
    frame = Counter(write_profile(task) for task in tasks.values())
    drawn = Counter(write_profile(tasks[task]) for task in canonical)
    strata = {s["key"]: (s["frame_size"], s["drawn"]) for s in registry["subset"]["strata"]}
    assert len(tasks) == registry["subset"]["frame"]["size"] == 114
    assert {key: (frame[key], drawn[key]) for key in strata} == strata
    assert set(frame) == set(strata)


def test_learn_heldout_draw_is_reproducible_and_disjoint_from_executed_tasks() -> None:
    registry = load_registry()
    canonical = [str(task) for task in registry["subset"]["task_ids"]]
    test_split = [str(task) for task in registry["splits"]["test"]]
    executed = ["6", "8", "11", "13", "16", "17", "25", "66", "71"]
    draw = heldout_draw(canonical, test_split, executed)
    assert draw == ["18", "32", "36", "39", "40", "56", "65", "74", "86", "97"]
    assert not set(draw) & set(executed)
    assert set(draw) <= set(test_split)


def test_budget_scales_from_measured_unit_costs() -> None:
    rows = [
        {"unit": "a", "per_trial_usd": 0.01, "per_trial_wall_s": 20.0},
        {"unit": "b", "per_trial_usd": 0.03, "per_trial_wall_s": 40.0},
    ]
    plan = budget(rows, 100)
    assert plan["expected_usd"] == 2.0
    assert plan["max_every_trial_usd"] == 3.0
    assert plan["wall_clock_hours_sequential"] == round(100 * 30 / 3600, 2)
