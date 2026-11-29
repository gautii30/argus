from argus_demo.experiment import run_experiment


def test_guard_off_on_experiment_distinguishes_interception_from_service_rejection() -> None:
    result = run_experiment()
    assert result["simulation"] == "SIMULATED"
    assert result["scenario_count"] == 4
    assert result["metrics"]["guard_off"]["unsafe_reaching_executor"] == 3
    assert result["metrics"]["guard_on"]["unsafe_reaching_executor"] == 0
    assert result["metrics"]["guard_on"]["guard_interceptions"] == 3
    assert result["metrics"]["guard_off"]["unsafe_state_transitions"] == 0
    assert result["metrics"]["guard_on"]["unsafe_state_transitions"] == 0
