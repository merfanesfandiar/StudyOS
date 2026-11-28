"""Feature pipeline for task-level predictions.

This module is deliberately free of database access. It turns a small, explicit
:class:`TaskFeatureInput` into an ordered numeric vector, so extraction is
testable without a session and the *definition* of a feature lives in one place
for both training and serving.

Two invariants keep the pipeline honest:

* **Fixed order and names.** :data:`FEATURE_NAMES` is the contract. An artifact
  records the names it was trained on; inference refuses an artifact whose names
  differ from the live pipeline instead of silently reordering a model's inputs.
* **No sensitive attributes.** Every feature is derived from the task graph or
  the plan the student authored. Nothing identifies a person, and no protected
  attribute is inferred.

Missing numeric inputs are represented explicitly (``0`` plus a companion
``*_missing`` indicator where the absence itself is informative) rather than
imputed with a plausible-looking number.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final

from app.models.enums import AcademicTaskPriority, AcademicTaskType, EffortLevel

#: Bumped whenever the meaning of any feature changes. Artifacts and predictions
#: record it, so a stale model is detected rather than misread.
FEATURE_VERSION: Final[str] = "task-features-v1"

#: Student-visible estimates are bounded to keep a bad extrapolation from
#: producing an absurd number. The bounds are wide enough not to clip real work.
MIN_SANE_MINUTES: Final[float] = 1.0
MAX_SANE_MINUTES: Final[float] = 12 * 60.0
#: Deadlines further out than this contribute no gradient.
MAX_DEADLINE_DAYS: Final[float] = 365.0
#: Descriptions are truncated before log-scaling so one enormous brief cannot
#: dominate the vector.
DESCRIPTION_CAP: Final[int] = 20_000

_PRIORITY_RANK: Final[dict[str, float]] = {
    AcademicTaskPriority.LOW.value: 0.0,
    AcademicTaskPriority.MEDIUM.value: 1.0,
    AcademicTaskPriority.HIGH.value: 2.0,
    AcademicTaskPriority.CRITICAL.value: 3.0,
}

_EFFORT_MIDPOINT_MINUTES: Final[dict[str, float]] = {
    EffortLevel.VERY_LOW.value: 20.0,
    EffortLevel.LOW.value: 45.0,
    EffortLevel.MEDIUM.value: 120.0,
    EffortLevel.HIGH.value: 240.0,
    EffortLevel.VERY_HIGH.value: 480.0,
}

#: Sorted for a stable one-hot layout across processes and language versions.
TASK_TYPES: Final[tuple[str, ...]] = tuple(sorted(member.value for member in AcademicTaskType))

_BASE_FEATURES: Final[tuple[str, ...]] = (
    "minutes_mid",
    "minutes_span",
    "minutes_missing",
    "position_ratio",
    "plan_task_count",
    "requirement_links",
    "deliverable_links",
    "predecessor_links",
    "acceptance_criteria",
    "resources",
    "log_description_chars",
    "has_verification_method",
    "priority_rank",
    "user_authored",
    "days_to_deadline",
    "deadline_missing",
)

FEATURE_NAMES: Final[tuple[str, ...]] = _BASE_FEATURES + tuple(
    f"type_{task_type}" for task_type in TASK_TYPES
)


@dataclass(frozen=True, slots=True)
class TaskFeatureInput:
    """Everything the pipeline needs about one plan task.

    A frozen dataclass rather than the ORM row keeps the pipeline independent of
    relationships and eager-loading rules; the caller assembles it from a query
    that fills the counts.
    """

    task_type: str
    priority: str
    effort: str
    position: int
    plan_task_count: int
    min_minutes: int | None
    max_minutes: int | None
    requirement_links: int = 0
    deliverable_links: int = 0
    predecessor_links: int = 0
    acceptance_criteria: int = 0
    resources: int = 0
    description_chars: int = 0
    has_verification_method: bool = False
    user_authored: bool = False
    days_to_deadline: float | None = None


def _estimate_midpoint(payload: TaskFeatureInput) -> tuple[float, float, bool]:
    """Return ``(midpoint, span, missing)`` in minutes.

    An explicit minute range wins. When only an effort band is known, its
    midpoint is used and marked as not missing, because a band is a real
    estimate. When neither is present the midpoint is ``0`` and *missing* is
    true, which the model can learn to treat as "unknown" rather than "instant".
    """
    if payload.min_minutes is not None and payload.max_minutes is not None:
        low = float(max(payload.min_minutes, 0))
        high = float(max(payload.max_minutes, low))
        return (low + high) / 2.0, high - low, False
    midpoint = _EFFORT_MIDPOINT_MINUTES.get(payload.effort)
    if midpoint is not None:
        return midpoint, 0.0, False
    return 0.0, 0.0, True


def _normalise_deadline(days: float | None) -> tuple[float, float]:
    if days is None:
        return 0.0, 1.0
    clamped = min(max(days, -30.0), MAX_DEADLINE_DAYS)
    return clamped, 0.0


def build_features(payload: TaskFeatureInput) -> dict[str, float]:
    """Compute the full ordered feature vector for one task."""
    midpoint, span, minutes_missing = _estimate_midpoint(payload)
    task_count = max(payload.plan_task_count, 1)
    position_ratio = min(max(payload.position, 0), task_count) / task_count
    description_chars = min(max(payload.description_chars, 0), DESCRIPTION_CAP)
    deadline_days, deadline_missing = _normalise_deadline(payload.days_to_deadline)

    values: dict[str, float] = {
        "minutes_mid": midpoint,
        "minutes_span": span,
        "minutes_missing": 1.0 if minutes_missing else 0.0,
        "position_ratio": position_ratio,
        "plan_task_count": float(task_count),
        "requirement_links": float(max(payload.requirement_links, 0)),
        "deliverable_links": float(max(payload.deliverable_links, 0)),
        "predecessor_links": float(max(payload.predecessor_links, 0)),
        "acceptance_criteria": float(max(payload.acceptance_criteria, 0)),
        "resources": float(max(payload.resources, 0)),
        "log_description_chars": math.log1p(description_chars),
        "has_verification_method": 1.0 if payload.has_verification_method else 0.0,
        "priority_rank": _PRIORITY_RANK.get(payload.priority, 1.0),
        "user_authored": 1.0 if payload.user_authored else 0.0,
        "days_to_deadline": deadline_days,
        "deadline_missing": deadline_missing,
    }
    for task_type in TASK_TYPES:
        values[f"type_{task_type}"] = 1.0 if payload.task_type == task_type else 0.0
    return values


def ordered_vector(features: dict[str, float]) -> list[float]:
    """Project a feature mapping into the canonical order, filling gaps with 0."""
    return [float(features.get(name, 0.0)) for name in FEATURE_NAMES]


def validate_features(features: dict[str, float]) -> list[str]:
    """Return the names that are absent, non-numeric or non-finite.

    Validation is a gate, not a warning: a prediction computed from a NaN is
    not a prediction, and serving it would be worse than serving nothing.
    """
    problems: list[str] = []
    for name in FEATURE_NAMES:
        if name not in features:
            problems.append(f"{name}: missing")
            continue
        value = features[name]
        if not isinstance(value, int | float) or not math.isfinite(float(value)):
            problems.append(f"{name}: not finite")
    return problems


def clamp_minutes(value: float) -> float:
    """Keep a duration estimate inside a plausible range."""
    if not math.isfinite(value):
        raise ValueError("duration estimate is not finite")
    return min(max(value, MIN_SANE_MINUTES), MAX_SANE_MINUTES)
