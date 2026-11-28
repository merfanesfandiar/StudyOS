"""Offline training entry point.

Training never happens inside a request. This command reads resolved outcomes for
one workspace, splits them, compares a linear model against the deterministic
baseline, and — only when the gate passes and the operator asks for it — writes an
artifact and registers it.

Examples::

    python -m app.modules.intelligence.train --workspace-id <uuid> --dry-run
    python -m app.modules.intelligence.train --workspace-id <uuid> --register
    python -m app.modules.intelligence.train --workspace-id <uuid> --register --promote

``--dry-run`` is the default. Registration writes an artifact but leaves the
model ``VALIDATED``; promotion is a separate flag so "it trained" and "it serves"
cannot be confused.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from app.core.config import get_settings
from app.db.session import SessionFactory
from app.models import MLDataset
from app.models.enums import MLTask
from app.modules.intelligence.artifact import artifact_path_for, write_artifact
from app.modules.intelligence.datasets import build_training_rows, split_rows
from app.modules.intelligence.features import FEATURE_VERSION
from app.modules.intelligence.registry import (
    next_version,
    promote,
    register_model,
)
from app.modules.intelligence.training import TrainOutcome, train_task

LABEL_SPECS: dict[MLTask, dict[str, Any]] = {
    MLTask.TASK_DURATION: {
        "label": "minutes",
        "source": "ml_outcomes.actual.duration_ms / 60000",
        "excludes": ["failed tasks", "tasks with no recorded duration"],
    },
    MLTask.TASK_FAILURE: {
        "label": "failed",
        "source": "ml_outcomes.actual.success inverted",
        "success_statuses": ["SUCCESS"],
    },
}


def _tasks(argument: str) -> list[MLTask]:
    if argument == "all":
        return [MLTask.TASK_DURATION, MLTask.TASK_FAILURE]
    return [MLTask(argument)]


async def _next_dataset_version(db: Any, task: MLTask, *, workspace_id: uuid.UUID) -> int:
    value = await db.scalar(
        select(func.max(MLDataset.version)).where(
            MLDataset.task == task.value, MLDataset.workspace_id == workspace_id
        )
    )
    return int(value or 0) + 1


async def _register(
    db: Any,
    *,
    workspace_id: uuid.UUID,
    outcome: TrainOutcome,
    split_metadata: dict[str, object],
    rows: int,
    groups: int,
    artifact_root: Path,
    promote_model: bool,
) -> dict[str, Any]:
    if outcome.artifact is None:
        return {"registered": False, "reason": "no artifact"}

    version = await next_version(db, outcome.task, workspace_id=workspace_id)
    relative = artifact_path_for(
        Path("") / str(workspace_id), outcome.task.value, version
    )
    absolute = artifact_path_for(
        artifact_root / str(workspace_id), outcome.task.value, version
    )
    write_artifact(absolute, outcome.artifact)

    dataset = MLDataset(
        workspace_id=workspace_id,
        task=outcome.task.value,
        version=await _next_dataset_version(db, outcome.task, workspace_id=workspace_id),
        feature_version=FEATURE_VERSION,
        rows=rows,
        groups=groups,
        label_spec=LABEL_SPECS[outcome.task],
        split=split_metadata,
        source="OUTCOME_LOG",
    )
    db.add(dataset)
    await db.flush()

    model = await register_model(
        db,
        workspace_id=workspace_id,
        task=outcome.task,
        artifact_path=str(relative),
        feature_version=FEATURE_VERSION,
        metrics=outcome.metrics,
        baselines=outcome.baselines,
        gate_passed=outcome.gate_passed,
        dataset_id=dataset.id,
        notes="; ".join(outcome.reasons) or None,
    )
    promoted = False
    if promote_model and outcome.gate_passed:
        await promote(db, model.id)
        promoted = True
    await db.commit()
    return {
        "registered": True,
        "model_id": str(model.id),
        "version": model.version,
        "status": model.status,
        "promoted": promoted,
        "artifact": str(absolute),
        "dataset_version": dataset.version,
        "trained_at": datetime.now(UTC).isoformat(),
    }


async def run(arguments: argparse.Namespace) -> list[dict[str, Any]]:
    settings = get_settings()
    workspace_id = uuid.UUID(arguments.workspace_id)
    root = Path(arguments.artifact_dir) if arguments.artifact_dir else settings.ml_artifact_dir
    if arguments.register and root.resolve() != settings.ml_artifact_dir.resolve():
        raise SystemExit(
            "--register requires the artifact directory the API serves from "
            f"({settings.ml_artifact_dir}); a registry row stores a path relative to it."
        )
    report: list[dict[str, Any]] = []

    async with SessionFactory() as db:
        for task in _tasks(arguments.task):
            rows = await build_training_rows(db, task, workspace_id=workspace_id)
            split = split_rows(rows)
            outcome = train_task(task, split)
            entry: dict[str, Any] = {
                "task": task.value,
                "resolved_rows": len(rows),
                "train_rows": len(split.train),
                "test_rows": len(split.test),
                "groups": len({row.group for row in rows}),
                "gate_passed": outcome.gate_passed,
                "reasons": outcome.reasons,
                "metrics": outcome.metrics,
                "baselines": outcome.baselines,
                "split": split.metadata,
            }
            minimum = settings.ml_min_training_rows
            if len(rows) < minimum:
                entry["reasons"] = [
                    f"awaiting data: {len(rows)} resolved outcomes, {minimum} required"
                ]
                entry["gate_passed"] = False
            if arguments.register and outcome.gate_passed:
                entry["registration"] = await _register(
                    db,
                    workspace_id=workspace_id,
                    outcome=outcome,
                    split_metadata=split.metadata,
                    rows=len(rows),
                    groups=len({row.group for row in rows}),
                    artifact_root=root,
                    promote_model=arguments.promote,
                )
            elif arguments.register:
                entry["registration"] = {"registered": False, "reason": "gate not passed"}
            report.append(entry)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Train and evaluate StudyOS ML models.")
    parser.add_argument(
        "--workspace-id", required=True, help="Workspace whose outcomes to learn from."
    )
    parser.add_argument(
        "--task",
        default="all",
        choices=[task.value for task in MLTask] + ["all"],
        help="Which task family to train.",
    )
    parser.add_argument("--artifact-dir", default=None, help="Override the artifact directory.")
    parser.add_argument(
        "--register",
        action="store_true",
        help="Write the artifact and register a VALIDATED model when the gate passes.",
    )
    parser.add_argument(
        "--promote",
        action="store_true",
        help="With --register, promote a gated model to PRODUCTION.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Accepted for clarity; the default.")
    arguments = parser.parse_args()
    report = asyncio.run(run(arguments))
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
