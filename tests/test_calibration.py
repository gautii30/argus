from datetime import UTC, datetime

import pytest
from argus_api.calibration import (
    CalibrationInputError,
    ReviewedLabel,
    estimate_adjusted_failure_rate,
    rogan_gladen_adjustment,
)
from fastapi.testclient import TestClient


def test_required_rogan_gladen_known_example() -> None:
    assert rogan_gladen_adjustment(0.12, sensitivity=0.85, specificity=0.95) == pytest.approx(
        0.0875
    )


def test_bootstrap_estimate_records_uncertainty_and_provenance() -> None:
    reviewed = (
        [ReviewedLabel(judge_failure=True, human_failure=True)] * 17
        + [ReviewedLabel(judge_failure=False, human_failure=True)] * 3
        + [ReviewedLabel(judge_failure=False, human_failure=False)] * 19
        + [ReviewedLabel(judge_failure=True, human_failure=False)]
    )
    result = estimate_adjusted_failure_rate(
        [True] * 12 + [False] * 88,
        reviewed,
        judge_version="judge-test-v1",
        calibration_source="SYNTHETIC unit-test labels",
        calibrated_at=datetime(2026, 10, 28, tzinfo=UTC),
        random_seed=42,
    )
    assert result.status == "available"
    assert result.raw_failure_rate == 0.12
    assert result.sensitivity == 0.85
    assert result.specificity == 0.95
    assert result.adjusted_failure_rate == pytest.approx(0.0875)
    assert result.confidence_interval_95 is not None
    assert result.confidence_interval_95[0] <= result.adjusted_failure_rate
    assert result.confidence_interval_95[1] >= result.adjusted_failure_rate
    assert result.calibration_sample_size == 40
    assert result.bootstrap_valid_draws >= 200
    assert "transfer" in result.limitation


def test_insufficient_positive_calibration_returns_no_adjusted_number() -> None:
    reviewed = [ReviewedLabel(judge_failure=False, human_failure=False)] * 20 + [
        ReviewedLabel(judge_failure=True, human_failure=True)
    ]
    result = estimate_adjusted_failure_rate(
        [True, False, False],
        reviewed,
        judge_version="judge-v1",
        calibration_source="reviewed sample",
    )
    assert result.status == "insufficient_calibration_data"
    assert result.adjusted_failure_rate is None
    assert result.confidence_interval_95 is None
    assert result.reason == "Need at least 10 human-labeled failures"


@pytest.mark.parametrize(
    ("raw", "sensitivity", "specificity"),
    [(-0.1, 0.8, 0.9), (0.1, 1.1, 0.9), (0.1, 0.4, 0.5)],
)
def test_adjustment_rejects_invalid_or_unidentifiable_inputs(
    raw: float, sensitivity: float, specificity: float
) -> None:
    with pytest.raises(CalibrationInputError):
        rogan_gladen_adjustment(raw, sensitivity, specificity)


def _labels(tp: int, fn: int, tn: int, fp: int) -> list[dict[str, bool]]:
    return (
        [{"judge_failure": True, "human_failure": True}] * tp
        + [{"judge_failure": False, "human_failure": True}] * fn
        + [{"judge_failure": False, "human_failure": False}] * tn
        + [{"judge_failure": True, "human_failure": False}] * fp
    )


def test_calibration_endpoint_reports_insufficient_data_without_estimate(
    client: TestClient, auth: dict[str, str]
) -> None:
    response = client.post(
        "/calibration/adjusted-failure-rate",
        headers=auth,
        json={
            "judge_population_failures": [True, False, False],
            "reviewed_labels": _labels(tp=2, fn=1, tn=5, fp=0),
            "judge_version": "judge-v1",
            "calibration_source": "SYNTHETIC_TEST_LABELS",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "insufficient_calibration_data"
    assert body["adjusted_failure_rate"] is None
    assert body["confidence_interval_95"] is None


def test_calibration_endpoint_rejects_invalid_and_unauthenticated_input(
    client: TestClient, auth: dict[str, str]
) -> None:
    empty = {
        "judge_population_failures": [],
        "reviewed_labels": [],
        "judge_version": "judge-v1",
        "calibration_source": "x",
    }
    assert (
        client.post("/calibration/adjusted-failure-rate", headers=auth, json=empty).status_code
        == 422
    )
    assert client.post("/calibration/adjusted-failure-rate", json=empty).status_code == 401


def test_calibration_endpoint_returns_interval_with_provenance(
    client: TestClient, auth: dict[str, str]
) -> None:
    response = client.post(
        "/calibration/adjusted-failure-rate",
        headers=auth,
        json={
            "judge_population_failures": [True] * 12 + [False] * 88,
            "reviewed_labels": _labels(tp=17, fn=3, tn=38, fp=2),
            "judge_version": "judge-v1",
            "calibration_source": "SYNTHETIC_TEST_LABELS",
        },
    )
    body = response.json()
    assert body["status"] == "available"
    low, high = body["confidence_interval_95"]
    assert 0 <= low <= body["adjusted_failure_rate"] <= high <= 1
    assert body["calibration_source"] == "SYNTHETIC_TEST_LABELS"
