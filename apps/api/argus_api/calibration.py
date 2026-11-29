from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from random import Random
from typing import Literal


class CalibrationInputError(ValueError):
    pass


@dataclass(frozen=True)
class ReviewedLabel:
    """Failure is the positive class for both judge and human labels."""

    judge_failure: bool
    human_failure: bool


@dataclass(frozen=True)
class ConfusionMatrix:
    true_positive: int
    false_positive: int
    true_negative: int
    false_negative: int

    @property
    def sample_size(self) -> int:
        return self.true_positive + self.false_positive + self.true_negative + self.false_negative

    @property
    def human_positive_count(self) -> int:
        return self.true_positive + self.false_negative

    @property
    def human_negative_count(self) -> int:
        return self.true_negative + self.false_positive

    @property
    def sensitivity(self) -> float:
        if not self.human_positive_count:
            raise CalibrationInputError("Sensitivity is undefined without human-labeled failures")
        return self.true_positive / self.human_positive_count

    @property
    def specificity(self) -> float:
        if not self.human_negative_count:
            raise CalibrationInputError("Specificity is undefined without human-labeled passes")
        return self.true_negative / self.human_negative_count

    @property
    def agreement(self) -> float:
        if not self.sample_size:
            raise CalibrationInputError("Agreement is undefined for an empty calibration sample")
        return (self.true_positive + self.true_negative) / self.sample_size


@dataclass(frozen=True)
class AdjustedFailureEstimate:
    status: Literal["available", "insufficient_calibration_data"]
    raw_failure_rate: float
    adjusted_failure_rate: float | None
    confidence_interval_95: tuple[float, float] | None
    sensitivity: float | None
    specificity: float | None
    agreement: float | None
    calibration_sample_size: int
    human_positive_count: int
    human_negative_count: int
    judge_version: str
    calibration_source: str
    calibrated_at: datetime
    bootstrap_valid_draws: int
    limitation: str
    reason: str | None = None


def confusion_matrix(labels: list[ReviewedLabel]) -> ConfusionMatrix:
    return ConfusionMatrix(
        true_positive=sum(label.judge_failure and label.human_failure for label in labels),
        false_positive=sum(label.judge_failure and not label.human_failure for label in labels),
        true_negative=sum(not label.judge_failure and not label.human_failure for label in labels),
        false_negative=sum(not label.judge_failure and label.human_failure for label in labels),
    )


def rogan_gladen_adjustment(
    raw_failure_rate: float, sensitivity: float, specificity: float
) -> float:
    for name, value in (
        ("raw_failure_rate", raw_failure_rate),
        ("sensitivity", sensitivity),
        ("specificity", specificity),
    ):
        if not 0 <= value <= 1:
            raise CalibrationInputError(f"{name} must be in [0, 1]")
    denominator = sensitivity + specificity - 1
    if denominator <= 0:
        raise CalibrationInputError("Judge error is not statistically identifiable")
    return (raw_failure_rate + specificity - 1) / denominator


def _quantile(sorted_values: list[float], probability: float) -> float:
    if not sorted_values:
        raise CalibrationInputError("Cannot calculate a quantile from no values")
    position = (len(sorted_values) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    fraction = position - lower
    return sorted_values[lower] * (1 - fraction) + sorted_values[upper] * fraction


def estimate_adjusted_failure_rate(
    judge_population_labels: list[bool],
    reviewed_labels: list[ReviewedLabel],
    *,
    judge_version: str,
    calibration_source: str,
    calibrated_at: datetime | None = None,
    minimum_human_positives: int = 10,
    minimum_human_negatives: int = 10,
    minimum_denominator: float = 0.05,
    bootstrap_draws: int = 2_000,
    random_seed: int = 0,
) -> AdjustedFailureEstimate:
    if not judge_population_labels:
        raise CalibrationInputError("At least one evaluated judge label is required")
    if bootstrap_draws < 200:
        raise CalibrationInputError("At least 200 bootstrap draws are required")
    raw_rate = sum(judge_population_labels) / len(judge_population_labels)
    matrix = confusion_matrix(reviewed_labels)
    calibrated = calibrated_at or datetime.now(UTC)
    limitation = (
        "Adjustment assumes sensitivity and specificity from the reviewed calibration sample "
        "transfer to the evaluated population."
    )

    def insufficient(reason: str) -> AdjustedFailureEstimate:
        return AdjustedFailureEstimate(
            status="insufficient_calibration_data",
            raw_failure_rate=raw_rate,
            adjusted_failure_rate=None,
            confidence_interval_95=None,
            sensitivity=None,
            specificity=None,
            agreement=matrix.agreement if matrix.sample_size else None,
            calibration_sample_size=matrix.sample_size,
            human_positive_count=matrix.human_positive_count,
            human_negative_count=matrix.human_negative_count,
            judge_version=judge_version,
            calibration_source=calibration_source,
            calibrated_at=calibrated,
            bootstrap_valid_draws=0,
            limitation=limitation,
            reason=reason,
        )

    if matrix.human_positive_count < minimum_human_positives:
        return insufficient(f"Need at least {minimum_human_positives} human-labeled failures")
    if matrix.human_negative_count < minimum_human_negatives:
        return insufficient(f"Need at least {minimum_human_negatives} human-labeled passes")
    sensitivity = matrix.sensitivity
    specificity = matrix.specificity
    if sensitivity + specificity - 1 <= minimum_denominator:
        return insufficient("Judge sensitivity and specificity yield an unstable denominator")

    adjusted = rogan_gladen_adjustment(raw_rate, sensitivity, specificity)
    rng = Random(random_seed)
    bootstrap_values: list[float] = []
    for _ in range(bootstrap_draws):
        population_sample = [
            judge_population_labels[rng.randrange(len(judge_population_labels))]
            for _ in judge_population_labels
        ]
        calibration_sample = [
            reviewed_labels[rng.randrange(len(reviewed_labels))] for _ in reviewed_labels
        ]
        sampled_matrix = confusion_matrix(calibration_sample)
        if not sampled_matrix.human_positive_count or not sampled_matrix.human_negative_count:
            continue
        sampled_sensitivity = sampled_matrix.sensitivity
        sampled_specificity = sampled_matrix.specificity
        if sampled_sensitivity + sampled_specificity - 1 <= minimum_denominator:
            continue
        sampled_raw = sum(population_sample) / len(population_sample)
        value = rogan_gladen_adjustment(sampled_raw, sampled_sensitivity, sampled_specificity)
        bootstrap_values.append(min(1.0, max(0.0, value)))

    if len(bootstrap_values) < 200:
        return insufficient("Too few statistically identifiable bootstrap draws")
    bootstrap_values.sort()
    return AdjustedFailureEstimate(
        status="available",
        raw_failure_rate=raw_rate,
        adjusted_failure_rate=min(1.0, max(0.0, adjusted)),
        confidence_interval_95=(
            _quantile(bootstrap_values, 0.025),
            _quantile(bootstrap_values, 0.975),
        ),
        sensitivity=sensitivity,
        specificity=specificity,
        agreement=matrix.agreement,
        calibration_sample_size=matrix.sample_size,
        human_positive_count=matrix.human_positive_count,
        human_negative_count=matrix.human_negative_count,
        judge_version=judge_version,
        calibration_source=calibration_source,
        calibrated_at=calibrated,
        bootstrap_valid_draws=len(bootstrap_values),
        limitation=limitation,
    )
