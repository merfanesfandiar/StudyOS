"""Training, evaluation and the promotion gate.

Training is a deliberate, offline operation. It runs from a snapshot of recorded
predictions whose outcomes are known, compares against the same deterministic
baseline that serves in production, and only marks a model validated when it
beats that baseline on held-out data.

The gate is the part worth reading. A model is not validated because it trained
without error; it is validated because it is *better than not using it*. When the
data cannot support that claim, the result says why and no model is produced.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Final

import numpy as np
from numpy.typing import NDArray
from sklearn.linear_model import (  # type: ignore[import-untyped]
    LinearRegression,
    LogisticRegression,
)
from sklearn.metrics import (  # type: ignore[import-untyped]
    f1_score,
    mean_absolute_error,
    mean_squared_error,
    precision_score,
    r2_score,
    recall_score,
    roc_auc_score,
)
from sklearn.preprocessing import StandardScaler  # type: ignore[import-untyped]

from app.models.enums import MLTask
from app.modules.intelligence.artifact import LinearArtifact
from app.modules.intelligence.baselines import (
    MIN_DURATION_SAMPLES,
    DurationBaseline,
)
from app.modules.intelligence.datasets import SplitResult, TrainingRow
from app.modules.intelligence.features import FEATURE_NAMES, FEATURE_VERSION

#: A model must beat the baseline by this relative margin. Five percent is the
#: smallest improvement that is plausibly real at the sample sizes this product
#: has; anything smaller is indistinguishable from noise.
MIN_RELATIVE_IMPROVEMENT: Final[float] = 0.05
#: Classification needs a minimum number of positives to say anything at all.
MIN_TRAIN_POSITIVES: Final[int] = 10
MIN_TEST_POSITIVES: Final[int] = 3
#: The minimum AUC that is meaningfully better than a coin flip.
MIN_AUC: Final[float] = 0.60


@dataclass(slots=True)
class TrainOutcome:
    task: MLTask
    artifact: LinearArtifact | None
    metrics: dict[str, Any] = field(default_factory=dict)
    baselines: dict[str, Any] = field(default_factory=dict)
    gate_passed: bool = False
    reasons: list[str] = field(default_factory=list)
    rows: int = 0
    groups: int = 0


def _task_type(features: dict[str, float]) -> str:
    for name in FEATURE_NAMES:
        if name.startswith("type_") and features.get(name, 0.0) >= 0.5:
            return name[len("type_") :]
    return "OTHER"


def _matrix(rows: list[TrainingRow]) -> NDArray[np.float64]:
    return np.asarray(
        [[float(row.features.get(name, 0.0)) for name in FEATURE_NAMES] for row in rows],
        dtype=float,
    )


def _labels(rows: list[TrainingRow]) -> NDArray[np.float64]:
    return np.asarray([float(row.label) for row in rows], dtype=float)


def _finite(value: float) -> float:
    return round(float(value), 6) if math.isfinite(float(value)) else 0.0


def train_task(task: MLTask, split: SplitResult) -> TrainOutcome:
    outcome = TrainOutcome(task=task, artifact=None)
    groups = {row.group for row in split.train} | {row.group for row in split.test}
    outcome.rows = len(split.train) + len(split.test)
    outcome.groups = len(groups)

    if task is MLTask.TASK_DURATION:
        return _train_duration(split, outcome)
    return _train_failure(split, outcome)


def _train_duration(split: SplitResult, outcome: TrainOutcome) -> TrainOutcome:
    if not split.is_usable():
        outcome.reasons.append(
            "not enough resolved duration outcomes to split into train and test"
        )
        return outcome
    train, test = split.train, split.test
    x_train, y_train = _matrix(train), _labels(train)
    x_test, y_test = _matrix(test), _labels(test)

    scaler = StandardScaler().fit(x_train)
    x_train_standardised = scaler.transform(x_train)
    model = LinearRegression().fit(x_train_standardised, y_train)
    predictions = model.predict(scaler.transform(x_test))
    predictions = np.clip(predictions, 0.0, None)

    residuals = y_train - model.predict(x_train_standardised)
    degrees_of_freedom = max(len(x_train) - x_train_standardised.shape[1], 1)
    residual_variance = float(np.sum(residuals**2) / degrees_of_freedom)
    covariance = np.linalg.pinv(x_train_standardised.T @ x_train_standardised)
    coefficient_variance = tuple(
        max(float(value), 0.0) for value in residual_variance * np.diag(covariance)
    )

    mae = mean_absolute_error(y_test, predictions)
    rmse = math.sqrt(mean_squared_error(y_test, predictions))
    r2 = r2_score(y_test, predictions) if len(test) >= 2 else 0.0

    baseline = DurationBaseline.from_history(
        [(_task_type(row.features), row.label * 60_000.0) for row in train]
    )
    baseline_predictions: list[float] = []
    baseline_truth: list[float] = []
    for row in test:
        estimate = baseline.predict(_task_type(row.features))
        if estimate is None:
            continue
        baseline_predictions.append(estimate.minutes)
        baseline_truth.append(row.label)
    baseline_mae = (
        mean_absolute_error(baseline_truth, baseline_predictions)
        if baseline_predictions
        else None
    )

    outcome.metrics = {
        "mae_minutes": _finite(mae),
        "rmse_minutes": _finite(rmse),
        "r2": _finite(r2),
        "train_rows": len(train),
        "test_rows": len(test),
        "test_groups": len({row.group for row in test}),
    }
    outcome.baselines = {
        "kind": "type-median",
        "mae_minutes": _finite(baseline_mae) if baseline_mae is not None else None,
        "comparable_test_rows": len(baseline_truth),
        "min_samples_per_type": MIN_DURATION_SAMPLES,
    }

    if baseline_mae is None:
        outcome.reasons.append("baseline could not score the same test rows")
        return outcome
    if baseline_mae <= 0:
        outcome.reasons.append("baseline has no error to improve on")
        return outcome
    improvement = (baseline_mae - mae) / baseline_mae
    outcome.metrics["relative_improvement_over_baseline"] = _finite(improvement)
    if improvement < MIN_RELATIVE_IMPROVEMENT:
        outcome.reasons.append(
            f"model does not beat the type-median baseline by {MIN_RELATIVE_IMPROVEMENT:.0%} "
            f"(observed {improvement:.1%})"
        )
        return outcome

    outcome.artifact = LinearArtifact(
        task=MLTask.TASK_DURATION.value,
        feature_version=FEATURE_VERSION,
        feature_names=FEATURE_NAMES,
        mean=tuple(float(value) for value in scaler.mean_),
        scale=tuple(float(value) for value in scaler.scale_),
        coefficients=tuple(float(value) for value in np.ravel(model.coef_)),
        intercept=float(model.intercept_),
        output="regression",
        training_rows=len(train),
        residual_std=math.sqrt(mean_squared_error(y_test, predictions)),
        coefficient_variance=coefficient_variance,
    )
    outcome.gate_passed = True
    return outcome


def _class_probabilities(
    model: Any, x_test: NDArray[np.float64]
) -> NDArray[np.float64]:
    probabilities = model.predict_proba(x_test)
    if probabilities.shape[1] == 1:
        return np.zeros(len(x_test)) if model.classes_[0] == 0 else np.ones(len(x_test))
    return np.asarray(probabilities[:, 1], dtype=float)


def _brier(truth: NDArray[np.float64], probability: NDArray[np.float64]) -> float:
    return float(np.mean((probability - truth) ** 2))


def _train_failure(split: SplitResult, outcome: TrainOutcome) -> TrainOutcome:
    if not split.is_usable():
        outcome.reasons.append(
            "not enough resolved failure outcomes to split into train and test"
        )
        return outcome
    train, test = split.train, split.test
    y_train, y_test = _labels(train), _labels(test)
    train_positives = int(y_train.sum())
    test_positives = int(y_test.sum())
    if train_positives < MIN_TRAIN_POSITIVES:
        outcome.reasons.append(
            f"only {train_positives} failure examples in training; "
            f"{MIN_TRAIN_POSITIVES} required"
        )
        return outcome
    if test_positives < MIN_TEST_POSITIVES:
        outcome.reasons.append(
            f"only {test_positives} failure examples in the holdout; "
            f"{MIN_TEST_POSITIVES} required"
        )
        return outcome

    x_train, x_test = _matrix(train), _matrix(test)
    scaler = StandardScaler().fit(x_train)
    x_train_standardised = scaler.transform(x_train)
    model = LogisticRegression(
        max_iter=1000, class_weight="balanced", C=1.0
    ).fit(x_train_standardised, y_train)
    probabilities = _class_probabilities(model, scaler.transform(x_test))
    predictions = (probabilities >= 0.5).astype(int)

    # Laplace approximation to the coefficient covariance: the Hessian of the
    # L2-penalised log-likelihood is ``I + XᵀWX`` (sklearn minimises
    # ``½‖w‖² + C·loss`` with C=1). The diagonal is enough for the approximate
    # interval the artifact serves; the UI says "approximate".
    train_probabilities = _class_probabilities(model, x_train_standardised)
    class_counts = np.bincount(y_train.astype(int), minlength=2)
    class_weights = len(y_train) / (2.0 * np.maximum(class_counts, 1))
    sample_weights = class_weights[y_train.astype(int)]
    weights = (
        train_probabilities * (1.0 - train_probabilities) * sample_weights
    )
    hessian = np.eye(x_train_standardised.shape[1]) + x_train_standardised.T @ (
        x_train_standardised * weights[:, None]
    )
    coefficient_variance = tuple(
        max(float(value), 0.0) for value in np.diag(np.linalg.pinv(hessian))
    )

    base_rate = float(y_train.mean())
    base_probability = np.full(len(y_test), base_rate, dtype=float)
    baseline_brier = _brier(y_test, base_probability)
    model_brier = _brier(y_test, probabilities)
    auc = roc_auc_score(y_test, probabilities)

    outcome.metrics = {
        "auc": _finite(auc),
        "brier": _finite(model_brier),
        "f1": _finite(f1_score(y_test, predictions, zero_division=0)),
        "precision": _finite(precision_score(y_test, predictions, zero_division=0)),
        "recall": _finite(recall_score(y_test, predictions, zero_division=0)),
        "train_rows": len(train),
        "test_rows": len(test),
        "train_positives": train_positives,
        "test_positives": test_positives,
        "base_rate": _finite(base_rate),
    }
    outcome.baselines = {
        "kind": "base-rate",
        "brier": _finite(baseline_brier),
        "base_rate": _finite(base_rate),
    }
    improvement = (
        (baseline_brier - model_brier) / baseline_brier if baseline_brier > 0 else 0.0
    )
    outcome.metrics["relative_improvement_over_baseline"] = _finite(improvement)

    if auc < MIN_AUC:
        outcome.reasons.append(
            f"holdout AUC {auc:.3f} is below the {MIN_AUC:.2f} floor"
        )
        return outcome
    if improvement < MIN_RELATIVE_IMPROVEMENT:
        outcome.reasons.append(
            "model does not improve on the base-rate Brier score by "
            f"{MIN_RELATIVE_IMPROVEMENT:.0%} (observed {improvement:.1%})"
        )
        return outcome

    outcome.artifact = LinearArtifact(
        task=MLTask.TASK_FAILURE.value,
        feature_version=FEATURE_VERSION,
        feature_names=FEATURE_NAMES,
        mean=tuple(float(value) for value in scaler.mean_),
        scale=tuple(float(value) for value in scaler.scale_),
        coefficients=tuple(float(value) for value in np.ravel(model.coef_)),
        intercept=float(np.ravel(model.intercept_)[0]),
        output="classification",
        threshold=0.5,
        training_rows=len(train),
        coefficient_variance=coefficient_variance,
    )
    outcome.gate_passed = True
    return outcome
