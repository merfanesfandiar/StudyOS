"""The Intelligence Orchestrator.

Its job is narrow on purpose: take a task, retrieve the features the task
pipeline defines, run either a promoted model or a deterministic baseline,
validate the answer, and return a structured result with provenance and
uncertainty. It is not a second agent runtime and it never decides *what* to do;
it answers "how long might this take" and "how likely is this to fail".

Serving rules, enforced here rather than trusted to callers:

* Only a ``PRODUCTION`` model is loaded for inference.
* An artifact that is missing, unreadable, for the wrong task, or for an older
  feature version is treated as unavailable; the baseline answers instead and the
  result says so. A prediction is never displayed from a model that cannot be
  validated.
* Recording the prediction is part of the same operation, so training data is
  produced by the real serving path from the first run.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AcademicWorkPlan,
    AgentRun,
    AgentTaskExecution,
    Assignment,
    MLModel,
    MLOutcome,
    MLPrediction,
    PlanTask,
    PlanTaskDeliverable,
    PlanTaskDependency,
    PlanTaskRequirement,
)
from app.models.enums import (
    AgentExecutionStatus,
    MLModelStatus,
    MLTask,
    OutcomeStatus,
    PredictionSource,
)
from app.modules.intelligence.artifact import (
    ArtifactError,
    LinearArtifact,
    load_artifact,
)
from app.modules.intelligence.baselines import DurationBaseline, FailureBaseline
from app.modules.intelligence.features import (
    FEATURE_VERSION,
    TaskFeatureInput,
    build_features,
    clamp_minutes,
    validate_features,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PredictionResult:
    task: MLTask
    source: PredictionSource
    model_version: str
    features: dict[str, float]
    payload: dict[str, Any]
    confidence: float | None
    latency_ms: int
    method: str
    explanation: str
    model_id: uuid.UUID | None = None

    @property
    def feature_version(self) -> str:
        return FEATURE_VERSION


@dataclass(frozen=True, slots=True)
class Baselines:
    duration: DurationBaseline
    failure: FailureBaseline


class ArtifactCache:
    """Loads artifacts from disk and caches them by path and modification time.

    Serving must not re-read and re-parse a JSON file on every prediction, and a
    rollback that replaces the file must take effect without a process restart.
    Keying on mtime gives both.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cache: dict[tuple[str, float], LinearArtifact] = {}

    def resolve(self, model: MLModel) -> Path:
        path = Path(model.artifact_path)
        return path if path.is_absolute() else self.root / path

    def load(self, model: MLModel) -> LinearArtifact:
        path = self.resolve(model)
        try:
            mtime = path.stat().st_mtime
        except OSError as exc:
            raise ArtifactError(f"artifact unavailable: {path}") from exc
        key = (str(path), mtime)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        artifact = load_artifact(path, expected_task=MLTask(model.task))
        if artifact.feature_version != FEATURE_VERSION:
            raise ArtifactError("artifact feature version is stale")
        self._cache[key] = artifact
        return artifact


class IntelligenceOrchestrator:
    def __init__(self, artifacts: ArtifactCache) -> None:
        self.artifacts = artifacts

    def predict_duration(
        self,
        features: dict[str, float],
        *,
        task_type: str,
        baseline: DurationBaseline,
        model: MLModel | None,
    ) -> PredictionResult | None:
        started = time.monotonic()
        problems = validate_features(features)
        if problems:
            logger.warning("ml_features_invalid", extra={"problems": problems[:5]})
            return None

        if model is not None and model.status == MLModelStatus.PRODUCTION.value:
            try:
                artifact = self.artifacts.load(model)
                if artifact.output != "regression":
                    raise ArtifactError("artifact is not a regression model")
                point = clamp_minutes(artifact.predict_one(features))
                spread = abs(artifact.residual_std) * 1.96
                low = clamp_minutes(max(point - spread, 0.0))
                high = clamp_minutes(point + spread)
                return PredictionResult(
                    task=MLTask.TASK_DURATION,
                    source=PredictionSource.MODEL,
                    model_version=f"{model.artifact_kind}:v{model.version}",
                    features=features,
                    payload={
                        "kind": "DURATION_MINUTES",
                        "minutes": round(point, 1),
                        "low_minutes": round(low, 1),
                        "high_minutes": round(high, 1),
                    },
                    confidence=None,
                    latency_ms=_elapsed_ms(started),
                    method="model:linear-v1",
                    explanation=(
                        "Estimated from a promoted model trained on this workspace's "
                        "completed tasks; the range reflects its training error."
                    ),
                    model_id=model.id,
                )
            except ArtifactError as exc:
                logger.warning(
                    "ml_model_unavailable",
                    extra={"model": str(model.id), "reason": str(exc)},
                )

        estimate = baseline.predict(task_type)
        if estimate is None:
            return None
        return PredictionResult(
            task=MLTask.TASK_DURATION,
            source=PredictionSource.BASELINE,
            model_version=estimate.method,
            features=features,
            payload={
                "kind": "DURATION_MINUTES",
                "minutes": round(estimate.minutes, 1),
                "low_minutes": round(estimate.low_minutes, 1),
                "high_minutes": round(estimate.high_minutes, 1),
                "sample_count": estimate.sample_count,
            },
            confidence=None,
            latency_ms=_elapsed_ms(started),
            method=estimate.method,
            explanation=(
                f"Median of {estimate.sample_count} completed tasks of this type. "
                "A statistical baseline, not a trained model."
            ),
        )

    def predict_failure(
        self,
        features: dict[str, float],
        *,
        task_type: str,
        baseline: FailureBaseline,
        model: MLModel | None,
    ) -> PredictionResult | None:
        started = time.monotonic()
        problems = validate_features(features)
        if problems:
            logger.warning("ml_features_invalid", extra={"problems": problems[:5]})
            return None

        if model is not None and model.status == MLModelStatus.PRODUCTION.value:
            try:
                artifact = self.artifacts.load(model)
                if artifact.output != "classification":
                    raise ArtifactError("artifact is not a classifier")
                point, low, high = artifact.predict_interval(features)
                probability = min(max(point, 0.0), 1.0)
                payload: dict[str, Any] = {
                    "kind": "FAILURE_PROBABILITY",
                    "probability": round(probability, 4),
                    "predicted_failure": probability >= artifact.threshold,
                }
                if artifact.coefficient_variance:
                    payload["low"] = round(min(max(low, 0.0), 1.0), 4)
                    payload["high"] = round(min(max(high, 0.0), 1.0), 4)
                return PredictionResult(
                    task=MLTask.TASK_FAILURE,
                    source=PredictionSource.MODEL,
                    model_version=f"{model.artifact_kind}:v{model.version}",
                    features=features,
                    payload=payload,
                    confidence=round(max(probability, 1.0 - probability), 4),
                    latency_ms=_elapsed_ms(started),
                    method="model:linear-v1",
                    explanation=(
                        "Estimated by a promoted model from this workspace's recorded "
                        "task outcomes. A probability, not a guarantee."
                    ),
                    model_id=model.id,
                )
            except ArtifactError as exc:
                logger.warning(
                    "ml_model_unavailable",
                    extra={"model": str(model.id), "reason": str(exc)},
                )

        estimate = baseline.predict(task_type)
        if estimate is None:
            return None
        return PredictionResult(
            task=MLTask.TASK_FAILURE,
            source=PredictionSource.BASELINE,
            model_version=estimate.method,
            features=features,
            payload={
                "kind": "FAILURE_PROBABILITY",
                "probability": round(estimate.probability, 4),
                "low": round(estimate.low, 4),
                "high": round(estimate.high, 4),
                "predicted_failure": estimate.probability >= 0.5,
                "sample_count": estimate.sample_count,
                "positives": estimate.positives,
            },
            confidence=round(max(estimate.probability, 1.0 - estimate.probability), 4),
            latency_ms=_elapsed_ms(started),
            method=estimate.method,
            explanation=(
                f"{estimate.positives} failures in {estimate.sample_count} observed tasks "
                "of this type. A statistical baseline, not a trained model."
            ),
        )


def _elapsed_ms(started: float) -> int:
    return max(int((time.monotonic() - started) * 1000), 0)


async def load_baselines(db: AsyncSession, *, workspace_id: uuid.UUID) -> Baselines:
    from app.modules.intelligence.datasets import load_execution_history

    observations = await load_execution_history(db, workspace_id=workspace_id)
    duration_observations = [
        (item.task_type, item.duration_ms)
        for item in observations
        if item.duration_ms is not None and not item.failed
    ]
    failure_observations = [(item.task_type, item.failed) for item in observations]
    return Baselines(
        duration=DurationBaseline.from_history(
            [(task_type, value) for task_type, value in duration_observations if value is not None]
        ),
        failure=FailureBaseline.from_history(failure_observations),
    )


async def load_production_models(
    db: AsyncSession, *, workspace_id: uuid.UUID
) -> dict[MLTask, MLModel]:
    rows = await db.execute(
        select(MLModel)
        .where(
            MLModel.status == MLModelStatus.PRODUCTION.value,
            MLModel.workspace_id == workspace_id,
        )
        .order_by(MLModel.version.desc())
    )
    models: dict[MLTask, MLModel] = {}
    for model in rows.scalars():
        models.setdefault(MLTask(model.task), model)
    return models


async def load_task_feature_inputs(
    db: AsyncSession, plan: AcademicWorkPlan
) -> list[tuple[PlanTask, TaskFeatureInput]]:
    """Assemble the pipeline input for every task in a plan, without lazy loads."""
    tasks = list(
        (
            await db.execute(
                select(PlanTask)
                .where(PlanTask.plan_id == plan.id)
                .order_by(PlanTask.position.asc(), PlanTask.key.asc())
            )
        ).scalars()
    )
    if not tasks:
        return []

    task_ids = [task.id for task in tasks]

    async def grouped_count(column: Any) -> dict[uuid.UUID, int]:
        result = await db.execute(
            select(column, func.count()).where(column.in_(task_ids)).group_by(column)
        )
        return {row[0]: int(row[1]) for row in result}

    requirement_counts = await grouped_count(PlanTaskRequirement.task_id)
    deliverable_counts = await grouped_count(PlanTaskDeliverable.task_id)
    dependency_counts = await grouped_count(PlanTaskDependency.successor_id)

    deadline = await db.scalar(
        select(Assignment.deadline)
        .join(AcademicWorkPlan, AcademicWorkPlan.assignment_id == Assignment.id)
        .where(AcademicWorkPlan.id == plan.id)
    )
    days_to_deadline: float | None = None
    if deadline is not None:
        now = datetime.now(UTC)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        days_to_deadline = (deadline - now).total_seconds() / 86_400.0

    task_count = len(tasks)
    payloads: list[tuple[PlanTask, TaskFeatureInput]] = []
    for task in tasks:
        payloads.append(
            (
                task,
                TaskFeatureInput(
                    task_type=task.type,
                    priority=task.priority,
                    effort=task.estimated_effort,
                    position=task.position,
                    plan_task_count=task_count,
                    min_minutes=task.min_minutes,
                    max_minutes=task.max_minutes,
                    requirement_links=requirement_counts.get(task.id, 0),
                    deliverable_links=deliverable_counts.get(task.id, 0),
                    predecessor_links=dependency_counts.get(task.id, 0),
                    acceptance_criteria=len(task.acceptance_criteria or []),
                    resources=len(task.resources or []),
                    description_chars=len(task.description or ""),
                    has_verification_method=bool(task.verification_method),
                    user_authored=task.is_user_authored,
                    days_to_deadline=days_to_deadline,
                ),
            )
        )
    return payloads


async def record_prediction(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    run_id: uuid.UUID | None,
    subject_id: uuid.UUID,
    result: PredictionResult,
) -> MLPrediction:
    prediction = MLPrediction(
        workspace_id=workspace_id,
        task=result.task.value,
        subject_kind="PLAN_TASK",
        subject_id=subject_id,
        run_id=run_id,
        model_id=result.model_id,
        source=result.source.value,
        model_version=result.model_version,
        feature_version=result.feature_version,
        features=result.features,
        prediction=result.payload,
        confidence=result.confidence,
        latency_ms=result.latency_ms,
    )
    db.add(prediction)
    return prediction


async def record_run_predictions(
    db: AsyncSession,
    run: AgentRun,
    plan: AcademicWorkPlan,
    orchestrator: IntelligenceOrchestrator,
) -> int:
    """Record one duration and one failure prediction per task, once per run.

    Every failure path is swallowed: a prediction is an enhancement, and an
    enhancement that can stop a student's run is a defect. The method returns how
    many rows it wrote so a caller can log a real number rather than a guess.
    """
    try:
        from app.core.config import get_settings

        if not get_settings().ml_enabled:
            return 0
        workspace_id = await db.scalar(
            select(Assignment.workspace_id).where(Assignment.id == run.assignment_id)
        )
        if workspace_id is None:
            return 0
        existing = await db.scalar(
            select(func.count())
            .select_from(MLPrediction)
            .where(
                MLPrediction.run_id == run.id,
                MLPrediction.subject_kind == "PLAN_TASK",
            )
        )
        if existing:
            return 0
        baselines = await load_baselines(db, workspace_id=workspace_id)
        models = await load_production_models(db, workspace_id=workspace_id)
        payloads = await load_task_feature_inputs(db, plan)
        written = 0
        for task, payload in payloads:
            features = build_features(payload)
            duration = orchestrator.predict_duration(
                features,
                task_type=payload.task_type,
                baseline=baselines.duration,
                model=models.get(MLTask.TASK_DURATION),
            )
            if duration is not None:
                await record_prediction(
                    db,
                    workspace_id=workspace_id,
                    run_id=run.id,
                    subject_id=task.id,
                    result=duration,
                )
                written += 1
            failure = orchestrator.predict_failure(
                features,
                task_type=payload.task_type,
                baseline=baselines.failure,
                model=models.get(MLTask.TASK_FAILURE),
            )
            if failure is not None:
                await record_prediction(
                    db,
                    workspace_id=workspace_id,
                    run_id=run.id,
                    subject_id=task.id,
                    result=failure,
                )
                written += 1
        if written:
            await db.flush()
        return written
    except Exception as exc:  # noqa: BLE001 - prediction must never fail a run
        logger.warning(
            "ml_predictions_not_recorded",
            extra={"run_id": str(run.id), "reason": str(exc)},
        )
        return 0


async def resolve_run_outcomes(db: AsyncSession, run: AgentRun) -> int:
    """Attach observed results to predictions recorded for this run.

    Called on a terminal transition. Idempotent: a prediction that already has an
    outcome is skipped. A task that was never attempted is marked ``VOID`` rather
    than scored as a failure, because a cancelled run says nothing about the
    task's difficulty.
    """
    try:
        predictions = list(
            (
                await db.execute(
                    select(MLPrediction)
                    .outerjoin(MLOutcome, MLOutcome.prediction_id == MLPrediction.id)
                    .where(
                        MLPrediction.run_id == run.id,
                        MLOutcome.id.is_(None),
                    )
                )
            ).scalars()
        )
        if not predictions:
            return 0
        resolved = 0
        for prediction in predictions:
            execution = await db.scalar(
                select(AgentTaskExecution)
                .where(
                    AgentTaskExecution.run_id == run.id,
                    AgentTaskExecution.task_id == prediction.subject_id,
                )
                .order_by(AgentTaskExecution.attempt.desc())
                .limit(1)
            )
            if execution is None:
                db.add(
                    MLOutcome(
                        prediction_id=prediction.id,
                        status=OutcomeStatus.VOID.value,
                        actual={"reason": "task_not_attempted"},
                        source="AGENT_EXECUTION",
                    )
                )
                resolved += 1
                continue
            actual: dict[str, Any] = {
                "status": execution.status,
                "duration_ms": execution.duration_ms,
                "success": execution.status == AgentExecutionStatus.SUCCESS.value,
            }
            db.add(
                MLOutcome(
                    prediction_id=prediction.id,
                    status=OutcomeStatus.RESOLVED.value,
                    actual=actual,
                    source="AGENT_EXECUTION",
                )
            )
            resolved += 1
        if resolved:
            await db.flush()
        return resolved
    except Exception as exc:  # noqa: BLE001 - never fail a state transition on ML
        logger.warning(
            "ml_outcomes_not_recorded",
            extra={"run_id": str(run.id), "reason": str(exc)},
        )
        return 0
