"""Model registry: versioned artifacts with a gated lifecycle.

The registry is the only place that knows which model versions exist and which
one may serve. Two rules are enforced here rather than trusted to callers:

* A model cannot reach ``PRODUCTION`` unless the offline gate passed. Promotion
  is a state transition, not a comment.
* Promoting one version deprecates the previous production version in the same
  transaction, so "which model served this prediction" always has exactly one
  answer and a rollback is a transition back rather than a restore.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import MLModel
from app.models.enums import MLModelStatus, MLTask

#: Legal lifecycle edges. Anything absent is refused, including self-transitions
#: and resurrecting an archived model.
_ALLOWED_TRANSITIONS: Final[dict[MLModelStatus, frozenset[MLModelStatus]]] = {
    MLModelStatus.EXPERIMENTAL: frozenset({MLModelStatus.VALIDATED, MLModelStatus.ARCHIVED}),
    MLModelStatus.VALIDATED: frozenset(
        {MLModelStatus.STAGING, MLModelStatus.PRODUCTION, MLModelStatus.ARCHIVED}
    ),
    MLModelStatus.STAGING: frozenset(
        {MLModelStatus.PRODUCTION, MLModelStatus.EXPERIMENTAL, MLModelStatus.ARCHIVED}
    ),
    MLModelStatus.PRODUCTION: frozenset(
        {MLModelStatus.DEPRECATED, MLModelStatus.ARCHIVED}
    ),
    MLModelStatus.DEPRECATED: frozenset(
        {MLModelStatus.PRODUCTION, MLModelStatus.ARCHIVED}
    ),
    MLModelStatus.ARCHIVED: frozenset(),
}


class RegistryError(RuntimeError):
    """A requested lifecycle change is not allowed."""


def can_transition(current: MLModelStatus, target: MLModelStatus) -> bool:
    return target in _ALLOWED_TRANSITIONS.get(current, frozenset())


async def next_version(db: AsyncSession, task: MLTask, *, workspace_id: uuid.UUID) -> int:
    highest = await db.scalar(
        select(MLModel.version)
        .where(MLModel.task == task.value, MLModel.workspace_id == workspace_id)
        .order_by(MLModel.version.desc())
        .limit(1)
    )
    return int(highest or 0) + 1


async def production_model(
    db: AsyncSession, task: MLTask, *, workspace_id: uuid.UUID
) -> MLModel | None:
    """The one model allowed to serve this task in this workspace, if any."""
    rows = await db.execute(
        select(MLModel)
        .where(
            MLModel.task == task.value,
            MLModel.status == MLModelStatus.PRODUCTION.value,
            MLModel.workspace_id == workspace_id,
        )
        .order_by(MLModel.version.desc())
        .limit(1)
    )
    return rows.scalars().first()


async def register_model(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: MLTask,
    artifact_path: str,
    feature_version: str,
    metrics: dict[str, Any],
    baselines: dict[str, Any],
    gate_passed: bool,
    dataset_id: uuid.UUID | None,
    artifact_kind: str = "linear-v1",
    notes: str | None = None,
) -> MLModel:
    """Insert a new model version in ``EXPERIMENTAL`` (or ``VALIDATED`` if gated).

    A passing gate validates the model but does *not* promote it: reaching
    production is a separate, deliberate act.
    """
    version = await next_version(db, task, workspace_id=workspace_id)
    model = MLModel(
        workspace_id=workspace_id,
        task=task.value,
        version=version,
        status=(
            MLModelStatus.VALIDATED.value
            if gate_passed
            else MLModelStatus.EXPERIMENTAL.value
        ),
        artifact_kind=artifact_kind,
        artifact_path=artifact_path,
        feature_version=feature_version,
        metrics=metrics,
        baselines=baselines,
        dataset_id=dataset_id,
        gate_passed=gate_passed,
        trained_at=datetime.now(UTC),
        notes=notes,
    )
    db.add(model)
    await db.flush()
    return model


async def transition(
    db: AsyncSession, model: MLModel, target: MLModelStatus
) -> MLModel:
    """Move a model through the lifecycle, refusing ungated promotion."""
    current = MLModelStatus(model.status)
    if not can_transition(current, target):
        raise RegistryError(f"cannot move {model.task} v{model.version} {current} -> {target}")
    if target is MLModelStatus.PRODUCTION and not model.gate_passed:
        raise RegistryError("refusing to promote a model that did not pass its gate")
    if target is MLModelStatus.PRODUCTION:
        previous = await production_model(
            db, MLTask(model.task), workspace_id=model.workspace_id
        )
        if previous is not None and previous.id != model.id:
            previous.status = MLModelStatus.DEPRECATED.value
        model.promoted_at = datetime.now(UTC)
    model.status = target.value
    await db.flush()
    return model


async def promote(db: AsyncSession, model_id: uuid.UUID) -> MLModel:
    model = await db.get(MLModel, model_id)
    if model is None:
        raise RegistryError("model not found")
    return await transition(db, model, MLModelStatus.PRODUCTION)


async def rollback(
    db: AsyncSession, task: MLTask, version: int, *, workspace_id: uuid.UUID
) -> MLModel:
    """Return a deprecated version to production, deprecating the current one."""
    model = await db.scalar(
        select(MLModel).where(
            MLModel.task == task.value,
            MLModel.version == version,
            MLModel.workspace_id == workspace_id,
        )
    )
    if model is None:
        raise RegistryError("model version not found")
    return await transition(db, model, MLModelStatus.PRODUCTION)
