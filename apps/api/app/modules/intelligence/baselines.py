"""Deterministic baselines: the bar a model has to clear.

A model that cannot beat the median of the same task type is not intelligence,
it is noise with extra steps. These baselines are cheap, explainable and always
available once any real execution exists, which is exactly what makes them a
fair comparison rather than a straw man.

Baselines also serve while no model is promoted yet. Two rules keep that honest:

* A duration estimate is only produced when the group (or the overall sample)
  has enough observations. Fewer than :data:`MIN_DURATION_SAMPLES` and the
  answer is *no estimate*, never a fabricated number.
* A failure rate is only produced once failures have actually been observed.
  "Zero failures in every run so far" is not evidence of zero risk, so the
  baseline declines to answer instead of reporting a confident 0%.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Final

from app.modules.intelligence.features import clamp_minutes

BASELINE_VERSION: Final[str] = "baseline-v1"
MIN_DURATION_SAMPLES: Final[int] = 5
MIN_FAILURE_SAMPLES: Final[int] = 20
MIN_FAILURE_POSITIVES: Final[int] = 3
#: Robust spread multiplier applied to the median absolute deviation.
MAD_TO_SIGMA: Final[float] = 1.4826


@dataclass(frozen=True, slots=True)
class DurationEstimate:
    minutes: float
    low_minutes: float
    high_minutes: float
    sample_count: int
    method: str


@dataclass(frozen=True, slots=True)
class FailureEstimate:
    probability: float
    low: float
    high: float
    sample_count: int
    positives: int
    method: str


def _median_interval(samples: list[float]) -> tuple[float, float, float]:
    median = statistics.median(samples)
    if len(samples) >= 2:
        deviations = [abs(value - median) for value in samples]
        spread = statistics.median(deviations) * MAD_TO_SIGMA
    else:
        spread = 0.0
    # Guarantee a non-degenerate interval: an estimate with zero uncertainty
    # claims a precision the data cannot support.
    spread = max(spread, median * 0.1, 1.0)
    return median, max(median - 1.5 * spread, 0.0), median + 1.5 * spread


@dataclass(frozen=True, slots=True)
class DurationBaseline:
    """Median minutes to complete a task, overall and per task type."""

    by_type: dict[str, tuple[float, float, float, int]]
    overall: tuple[float, float, float, int] | None

    @classmethod
    def from_history(cls, observations: list[tuple[str, float]]) -> DurationBaseline:
        """Build from ``(task_type, duration_ms)`` pairs of successful work."""
        grouped: dict[str, list[float]] = {}
        for task_type, duration_ms in observations:
            if not math.isfinite(duration_ms) or duration_ms <= 0:
                continue
            grouped.setdefault(task_type, []).append(duration_ms / 60_000.0)
        by_type = {
            task_type: (*_median_interval(samples), len(samples))
            for task_type, samples in grouped.items()
            if len(samples) >= MIN_DURATION_SAMPLES
        }
        all_samples = [minutes for samples in grouped.values() for minutes in samples]
        overall = (
            (*_median_interval(all_samples), len(all_samples))
            if len(all_samples) >= MIN_DURATION_SAMPLES
            else None
        )
        return cls(by_type=by_type, overall=overall)

    def predict(self, task_type: str) -> DurationEstimate | None:
        group = self.by_type.get(task_type)
        if group is not None:
            median, low, high, count = group
            method = f"{BASELINE_VERSION}:type-median"
        elif self.overall is not None:
            median, low, high, count = self.overall
            method = f"{BASELINE_VERSION}:overall-median"
        else:
            return None
        return DurationEstimate(
            minutes=clamp_minutes(median),
            low_minutes=clamp_minutes(low),
            high_minutes=clamp_minutes(high),
            sample_count=count,
            method=method,
        )


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval, which behaves at small counts and extremes."""
    if total <= 0:
        return 0.0, 1.0
    p = successes / total
    denominator = 1.0 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denominator
    return max(centre - margin, 0.0), min(centre + margin, 1.0)


@dataclass(frozen=True, slots=True)
class FailureBaseline:
    """Empirical failure rate, overall and per task type."""

    by_type: dict[str, tuple[float, float, float, int, int]]
    overall: tuple[float, float, float, int, int] | None

    @classmethod
    def from_history(cls, observations: list[tuple[str, bool]]) -> FailureBaseline:
        """Build from ``(task_type, failed)`` pairs."""
        grouped: dict[str, list[bool]] = {}
        for task_type, failed in observations:
            grouped.setdefault(task_type, []).append(failed)

        def _summarise(values: list[bool]) -> tuple[float, float, float, int, int] | None:
            total = len(values)
            positives = sum(1 for value in values if value)
            if total < MIN_FAILURE_SAMPLES or positives < MIN_FAILURE_POSITIVES:
                return None
            low, high = wilson_interval(positives, total)
            return positives / total, low, high, total, positives

        by_type = {
            task_type: summary
            for task_type, values in grouped.items()
            if (summary := _summarise(values)) is not None
        }
        all_values = [value for values in grouped.values() for value in values]
        return cls(by_type=by_type, overall=_summarise(all_values))

    def predict(self, task_type: str) -> FailureEstimate | None:
        group = self.by_type.get(task_type)
        if group is not None:
            probability, low, high, total, positives = group
            method = f"{BASELINE_VERSION}:type-rate"
        elif self.overall is not None:
            probability, low, high, total, positives = self.overall
            method = f"{BASELINE_VERSION}:overall-rate"
        else:
            return None
        return FailureEstimate(
            probability=probability,
            low=low,
            high=high,
            sample_count=total,
            positives=positives,
            method=method,
        )
