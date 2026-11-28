"""Framework-independent model artifacts.

An artifact is plain JSON, not a pickled estimator. That choice is operational,
not stylistic:

* A pickle is executable content. Loading one is arbitrary code execution from a
  file that may have been replaced, so it is the wrong format for a serving path
  that runs on every request.
* A JSON linear model can be inspected, diffed, validated and re-implemented in
  any language. It keeps inference independent of scikit-learn and of the Python
  version that trained it.

Only two shapes are supported, and both are small on purpose: a linear
regression and a logistic classifier. A tabular task with a hundred rows and a
dozen features does not justify anything larger, and an artifact that cannot be
read by eye cannot be audited.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from app.models.enums import MLTask
from app.modules.intelligence.features import FEATURE_NAMES, FEATURE_VERSION, ordered_vector

ARTIFACT_KIND: Final[str] = "linear-v1"
ARTIFACT_SCHEMA_VERSION: Final[int] = 1

OutputKind = Literal["regression", "classification"]


class ArtifactError(RuntimeError):
    """The artifact is unreadable, incompatible or internally inconsistent."""


@dataclass(frozen=True, slots=True)
class LinearArtifact:
    """A validated linear model in its portable form."""

    task: str
    feature_version: str
    feature_names: tuple[str, ...]
    mean: tuple[float, ...]
    scale: tuple[float, ...]
    coefficients: tuple[float, ...]
    intercept: float
    output: OutputKind
    threshold: float = 0.5
    training_rows: int = 0
    #: Standard deviation of the training residuals, used to turn a point
    #: estimate into an honest interval. Zero means "not recorded", and callers
    #: must then decline to state an interval rather than invent one.
    residual_std: float = 0.0
    #: Diagonal of the fitted coefficient covariance, used for an approximate
    #: interval on a classifier's probability. Empty means "not recorded"; the
    #: caller then reports no interval rather than a fabricated one.
    coefficient_variance: tuple[float, ...] = ()

    def predict_one(self, features: dict[str, float]) -> float:
        """Standardise, dot, add the intercept; then apply the output link."""
        total = self._linear_predictor(features)
        if self.output == "regression":
            return total
        return _sigmoid(total)

    def predict_interval(self, features: dict[str, float]) -> tuple[float, float, float]:
        """Point estimate plus an approximate 95% interval, or a degenerate one.

        For a classifier the interval is the delta-method interval on the linear
        predictor, mapped through the logistic link. It is approximate: the
        artifact stores the diagonal of the coefficient covariance, not the full
        matrix, so the interval ignores correlation between coefficients. That
        is stated rather than hidden; a caller that needs a calibrated interval
        must not pretend this one is exact.
        """
        point = self.predict_one(features)
        if not self.coefficient_variance:
            return point, point, point
        variance = 0.0
        for value, mean, scale, coefficient_variance in zip(
            ordered_vector(features),
            self.mean,
            self.scale,
            self.coefficient_variance,
            strict=True,
        ):
            standardised = 0.0 if scale == 0.0 else (value - mean) / scale
            variance += standardised * standardised * coefficient_variance
        standard_error = math.sqrt(max(variance, 0.0))
        if self.output == "regression":
            total_variance = variance + self.residual_std * self.residual_std
            spread = 1.96 * math.sqrt(max(total_variance, 0.0))
            return point, point - spread, point + spread
        linear = _logit(point)
        return (
            point,
            _sigmoid(linear - 1.96 * standard_error),
            _sigmoid(linear + 1.96 * standard_error),
        )

    def _linear_predictor(self, features: dict[str, float]) -> float:
        if self.feature_version != FEATURE_VERSION:
            raise ArtifactError(
                f"artifact feature version {self.feature_version!r} "
                f"does not match pipeline {FEATURE_VERSION!r}"
            )
        if self.feature_names != FEATURE_NAMES:
            raise ArtifactError("artifact feature names do not match the live pipeline")
        vector = ordered_vector(features)
        if len(vector) != len(self.coefficients):
            raise ArtifactError("feature count does not match coefficients")
        total = self.intercept
        for value, mean, scale, coefficient in zip(
            vector, self.mean, self.scale, self.coefficients, strict=True
        ):
            standardised = 0.0 if scale == 0.0 else (value - mean) / scale
            total += coefficient * standardised
        return total

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": ARTIFACT_SCHEMA_VERSION,
            "kind": ARTIFACT_KIND,
            "task": self.task,
            "feature_version": self.feature_version,
            "feature_names": list(self.feature_names),
            "mean": list(self.mean),
            "scale": list(self.scale),
            "coefficients": list(self.coefficients),
            "intercept": self.intercept,
            "output": self.output,
            "threshold": self.threshold,
            "training_rows": self.training_rows,
            "residual_std": self.residual_std,
            "coefficient_variance": list(self.coefficient_variance),
        }

    @classmethod
    def from_json(
        cls, payload: dict[str, Any], *, expected_task: MLTask | None = None
    ) -> LinearArtifact:
        if payload.get("schema_version") != ARTIFACT_SCHEMA_VERSION:
            raise ArtifactError("unsupported artifact schema version")
        if payload.get("kind") != ARTIFACT_KIND:
            raise ArtifactError(f"unsupported artifact kind {payload.get('kind')!r}")
        task = str(payload.get("task", ""))
        if expected_task is not None and task != expected_task.value:
            raise ArtifactError(f"artifact is for {task!r}, expected {expected_task.value!r}")
        output = payload.get("output")
        if output not in ("regression", "classification"):
            raise ArtifactError(f"unsupported output {output!r}")

        names = tuple(str(name) for name in payload.get("feature_names", []))
        mean = _float_tuple(payload.get("mean"), "mean")
        scale = _float_tuple(payload.get("scale"), "scale")
        coefficients = _float_tuple(payload.get("coefficients"), "coefficients")
        if not (len(names) == len(mean) == len(scale) == len(coefficients)):
            raise ArtifactError("feature_names, mean, scale and coefficients differ in length")
        coefficient_variance = _float_tuple(
            payload.get("coefficient_variance", []), "coefficient_variance"
        )
        if coefficient_variance and len(coefficient_variance) != len(coefficients):
            raise ArtifactError("coefficient_variance must match coefficients in length")
        if any(value < 0.0 for value in coefficient_variance):
            raise ArtifactError("coefficient_variance cannot be negative")
        intercept = _finite(payload.get("intercept"), "intercept")
        threshold = _finite(payload.get("threshold", 0.5), "threshold")
        if not 0.0 < threshold < 1.0:
            raise ArtifactError("threshold must lie strictly between 0 and 1")
        return cls(
            task=task,
            feature_version=str(payload.get("feature_version", "")),
            feature_names=names,
            mean=mean,
            scale=scale,
            coefficients=coefficients,
            intercept=intercept,
            output=output,
            threshold=threshold,
            training_rows=int(payload.get("training_rows", 0)),
            residual_std=_finite(payload.get("residual_std", 0.0), "residual_std"),
            coefficient_variance=coefficient_variance,
        )


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ArtifactError(f"{name} is not a number")
    number = float(value)
    if not math.isfinite(number):
        raise ArtifactError(f"{name} is not finite")
    return number


def _float_tuple(value: object, name: str) -> tuple[float, ...]:
    if not isinstance(value, list):
        raise ArtifactError(f"{name} is not a list")
    return tuple(_finite(item, f"{name}[{index}]") for index, item in enumerate(value))


def _sigmoid(value: float) -> float:
    if value >= 0.0:
        return 1.0 / (1.0 + math.exp(-value))
    exponent = math.exp(value)
    return exponent / (1.0 + exponent)


def _logit(probability: float) -> float:
    """Inverse of :func:`_sigmoid`, clamped away from the exact bounds."""
    bounded = min(max(probability, 1e-9), 1.0 - 1e-9)
    return math.log(bounded / (1.0 - bounded))


def artifact_path_for(root: Path, task: str, version: int) -> Path:
    """Stable, versioned relative location for one artifact."""
    return root / task.lower() / f"v{version}.json"


def write_artifact(path: Path, artifact: LinearArtifact) -> None:
    """Write atomically, so a partially written file is never served."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(artifact.to_json(), indent=2, sort_keys=True))
    temporary.replace(path)


def read_artifact(path: Path) -> dict[str, Any]:
    """Read and JSON-parse an artifact file.

    Returns the raw mapping; :meth:`LinearArtifact.from_json` validates it. Kept
    separate so a caller can distinguish "file missing" from "file invalid".
    """
    if not path.is_file():
        raise ArtifactError(f"artifact not found: {path}")
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ArtifactError(f"artifact is not valid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise ArtifactError("artifact root is not an object")
    return payload


def load_artifact(path: Path, *, expected_task: MLTask | None = None) -> LinearArtifact:
    return LinearArtifact.from_json(read_artifact(path), expected_task=expected_task)
