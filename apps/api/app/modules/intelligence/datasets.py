"""Dataset construction, label derivation and leakage-safe splitting.

A training row is never fabricated. There are exactly two sources:

* ``ml_predictions`` joined to ``ml_outcomes`` — the honest path. Features are
  the snapshot taken *before* the outcome was known, so training sees what
  serving saw.
* aggregate execution history — used only for baselines, never to invent a
  per-row feature vector after the fact.

The split is temporal *and* grouped by run: all tasks from one run land on the
same side, because tasks in a run share a plan, a model and a set of conditions.
A random row split would put a run's easy tasks in training and its hard tasks
in the test set and report a number that predicts nothing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AgentRun,
    AgentTaskExecution,
    Assignment,
    MLOutcome,
    MLPrediction,
    PlanTask,
)
from app.models.enums import AgentExecutionStatus, MLTask, OutcomeStatus

#: Statuses that count as success. ``PARTIAL_SUCCESS`` is not success: the task
#: did not produce what it promised, which is exactly what a failure model is
#: asked to anticipate.
SUCCESS_STATUSES: Final[frozenset[str]] = frozenset({AgentExecutionStatus.SUCCESS.value})

MIN_TRAIN_ROWS: Final[int] = 40
MIN_TEST_ROWS: Final[int] = 10
MIN_GROUPS: Final[int] = 8


@dataclass(frozen=True, slots=True)
class TrainingRow:
    features: dict[str, float]
    label: float
    group: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class SplitResult:
    train: list[TrainingRow]
    test: list[TrainingRow]
    metadata: dict[str, object] = field(default_factory=dict)

    def is_usable(self) -> bool:
        groups = {row.group for row in self.train} | {row.group for row in self.test}
        return (
            len(self.train) >= MIN_TRAIN_ROWS
            and len(self.test) >= MIN_TEST_ROWS
            and len(groups) >= MIN_GROUPS
        )


@dataclass(frozen=True, slots=True)
class ExecutionObservation:
    task_type: str
    duration_ms: float | None
    failed: bool


def _duration_label(task: MLTask, actual: dict[str, object]) -> float | None:
    if task is not MLTask.TASK_DURATION:
        return None
    raw = actual.get("duration_ms")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    minutes = float(raw) / 60_000.0
    return minutes if minutes > 0 else None


def _failure_label(task: MLTask, actual: dict[str, object]) -> float | None:
    if task is not MLTask.TASK_FAILURE:
        return None
    success = actual.get("success")
    if isinstance(success, bool):
        return 0.0 if success else 1.0
    status = actual.get("status")
    if isinstance(status, str):
        return 0.0 if status in SUCCESS_STATUSES else 1.0
    return None


def label_for(task: MLTask, actual: dict[str, object]) -> float | None:
    """Derive the label from a stored outcome, or ``None`` if it is unusable."""
    return _duration_label(task, actual) if task is MLTask.TASK_DURATION else _failure_label(
        task, actual
    )


def split_rows(rows: list[TrainingRow], *, train_fraction: float = 0.8) -> SplitResult:
    """Temporal split at run granularity: whole groups go to one side."""
    if not rows:
        return SplitResult(train=[], test=[], metadata={"reason": "no rows"})
    ordered = sorted(rows, key=lambda row: row.created_at)
    group_first_seen: dict[str, datetime] = {}
    for row in ordered:
        group_first_seen.setdefault(row.group, row.created_at)
    groups = sorted(group_first_seen, key=lambda group: group_first_seen[group])

    target = max(int(len(ordered) * train_fraction), 1)
    train_groups: set[str] = set()
    accumulated = 0
    for group in groups[:-1]:
        if accumulated >= target:
            break
        train_groups.add(group)
        accumulated += sum(1 for row in ordered if row.group == group)
    if not train_groups:
        train_groups.add(groups[0])

    train = [row for row in ordered if row.group in train_groups]
    test = [row for row in ordered if row.group not in train_groups]
    return SplitResult(
        train=train,
        test=test,
        metadata={
            "method": "temporal-group",
            "train_fraction": train_fraction,
            "train_groups": len({row.group for row in train}),
            "test_groups": len({row.group for row in test}),
            "train_rows": len(train),
            "test_rows": len(test),
        },
    )


async def build_training_rows(
    db: AsyncSession, task: MLTask, *, workspace_id: uuid.UUID
) -> list[TrainingRow]:
    """Read resolved predictions for one workspace and one task.

    Scoped by workspace on purpose: training data is not mixed across tenants
    without an explicit governance decision, so a model fitted here reflects the
    history of the workspace it serves.
    """
    result = await db.execute(
        select(MLPrediction.features, MLPrediction.run_id, MLPrediction.subject_id,
               MLPrediction.created_at, MLOutcome.actual)
        .join(MLOutcome, MLOutcome.prediction_id == MLPrediction.id)
        .where(
            MLPrediction.task == task.value,
            MLPrediction.workspace_id == workspace_id,
            MLOutcome.status == OutcomeStatus.RESOLVED.value,
        )
        .order_by(MLPrediction.created_at.asc())
    )
    rows: list[TrainingRow] = []
    for features, run_id, subject_id, created_at, actual in result:
        if not isinstance(features, dict) or not isinstance(actual, dict):
            continue
        label = label_for(task, actual)
        if label is None:
            continue
        group = str(run_id) if run_id is not None else str(subject_id)
        rows.append(
            TrainingRow(
                features={str(key): float(value) for key, value in features.items()},
                label=label,
                group=group,
                created_at=created_at,
            )
        )
    return rows


async def load_execution_history(
    db: AsyncSession, *, workspace_id: uuid.UUID
) -> list[ExecutionObservation]:
    """Final attempt per (run, task), used only to fit baselines.

    The final attempt is the one the run actually ended with. Counting every
    attempt would let a retried task contribute twice and would label a task that
    recovered on retry as both a success and a failure.
    """
    result = await db.execute(
        select(
            AgentTaskExecution.run_id,
            AgentTaskExecution.task_id,
            AgentTaskExecution.attempt,
            AgentTaskExecution.status,
            AgentTaskExecution.duration_ms,
            PlanTask.type,
        )
        .join(PlanTask, PlanTask.id == AgentTaskExecution.task_id)
        .join(AgentRun, AgentRun.id == AgentTaskExecution.run_id)
        .join(Assignment, Assignment.id == AgentRun.assignment_id)
        .where(
            Assignment.workspace_id == workspace_id,
            AgentTaskExecution.task_id.is_not(None),
        )
    )
    final: dict[tuple[uuid.UUID, uuid.UUID], tuple[int, str, int | None, str]] = {}
    for run_id, task_id, attempt, status, duration_ms, task_type in result:
        if task_id is None:
            continue
        key = (run_id, task_id)
        previous = final.get(key)
        if previous is None or attempt > previous[0]:
            final[key] = (attempt, status, duration_ms, task_type)
    observations: list[ExecutionObservation] = []
    for _attempt, status, duration_ms, task_type in final.values():
        failed = status not in SUCCESS_STATUSES
        observations.append(
            ExecutionObservation(
                task_type=task_type,
                duration_ms=float(duration_ms) if duration_ms is not None else None,
                failed=failed,
            )
        )
    return observations
