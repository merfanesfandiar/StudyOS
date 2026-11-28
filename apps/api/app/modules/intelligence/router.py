"""Read-only intelligence endpoints.

The workspace asks one question: "what did the system estimate for this
assignment's tasks, and where did that estimate come from?" It gets recorded
predictions or an explicit reason there are none. It never gets a placeholder.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import get_current_user
from app.db.session import get_db
from app.models import (
    AgentRun,
    Assignment,
    MLModel,
    MLPrediction,
    PlanTask,
    User,
    WorkspaceMember,
)
from app.models.enums import MLTask
from app.modules.assignments.service import load_owned_assignment
from app.modules.intelligence.schemas import (
    AssignmentInsightsResponse,
    InsightEstimate,
    RegisteredModel,
    RegisteredModelsResponse,
    TaskInsight,
)

router = APIRouter(prefix="/api/v1/intelligence", tags=["intelligence"])

_DISABLED_REASON = "Insights are turned off in this deployment."
_NO_RUN_REASON = "Start an agent run on this assignment to collect estimates."
_NO_DATA_REASON = "No estimates were recorded for the most recent run."
_DELETED_PLAN_REASON = "The plan these estimates described no longer exists."


def _estimate(prediction: MLPrediction) -> InsightEstimate | None:
    payload = prediction.prediction or {}
    kind = payload.get("kind")
    if not isinstance(kind, str):
        return None
    return InsightEstimate(
        kind=kind,
        minutes=_optional_float(payload.get("minutes")),
        low_minutes=_optional_float(payload.get("low_minutes")),
        high_minutes=_optional_float(payload.get("high_minutes")),
        probability=_optional_float(payload.get("probability")),
        low=_optional_float(payload.get("low")),
        high=_optional_float(payload.get("high")),
        predicted_failure=(
            payload.get("predicted_failure")
            if isinstance(payload.get("predicted_failure"), bool)
            else None
        ),
        confidence=prediction.confidence,
        source=prediction.source,
        model_version=prediction.model_version,
        explanation=_explanation(prediction.source, prediction.model_version),
        sample_count=_optional_int(payload.get("sample_count")),
        recorded_at=prediction.created_at,
    )


def _explanation(source: str, model_version: str) -> str:
    if source == "MODEL":
        return f"Promoted model {model_version}, trained on this workspace's outcomes."
    return f"Statistical baseline {model_version} from recorded execution history."


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


@router.get("/insights", response_model=AssignmentInsightsResponse)
async def assignment_insights(
    assignment_id: UUID = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AssignmentInsightsResponse:
    settings = get_settings()
    assignment: Assignment = await load_owned_assignment(assignment_id, user.id, db)
    if not settings.ml_enabled or not settings.ml_insights_enabled:
        return AssignmentInsightsResponse(available=False, reason=_DISABLED_REASON)

    run = await db.scalar(
        select(AgentRun)
        .where(AgentRun.assignment_id == assignment.id)
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    )
    if run is None:
        return AssignmentInsightsResponse(available=False, reason=_NO_RUN_REASON)

    predictions = list(
        (
            await db.execute(
                select(MLPrediction).where(
                    MLPrediction.run_id == run.id,
                    MLPrediction.workspace_id == assignment.workspace_id,
                )
            )
        ).scalars()
    )
    if not predictions or run.plan_id is None:
        return AssignmentInsightsResponse(
            available=False, reason=_NO_DATA_REASON, run_id=run.id
        )

    tasks = list(
        (
            await db.execute(
                select(PlanTask)
                .where(PlanTask.plan_id == run.plan_id)
                .order_by(PlanTask.position.asc(), PlanTask.key.asc())
            )
        ).scalars()
    )
    if not tasks:
        return AssignmentInsightsResponse(
            available=False, reason=_DELETED_PLAN_REASON, run_id=run.id
        )

    by_subject: dict[UUID, list[MLPrediction]] = {}
    for prediction in predictions:
        by_subject.setdefault(prediction.subject_id, []).append(prediction)

    insights: list[TaskInsight] = []
    recorded_at = None
    for task in tasks:
        duration = None
        failure = None
        for prediction in by_subject.get(task.id, []):
            if prediction.task == MLTask.TASK_DURATION.value:
                duration = _estimate(prediction)
            elif prediction.task == MLTask.TASK_FAILURE.value:
                failure = _estimate(prediction)
        if duration is None and failure is None:
            continue
        insights.append(
            TaskInsight(
                task_id=task.id,
                task_key=task.key,
                title=task.title,
                duration=duration,
                failure=failure,
            )
        )
        for prediction in by_subject.get(task.id, []):
            if recorded_at is None or prediction.created_at > recorded_at:
                recorded_at = prediction.created_at

    if not insights:
        return AssignmentInsightsResponse(
            available=False, reason=_NO_DATA_REASON, run_id=run.id
        )

    return AssignmentInsightsResponse(
        available=True,
        run_id=run.id,
        recorded_at=recorded_at,
        tasks=insights,
    )


@router.get("/models", response_model=RegisteredModelsResponse)
async def registered_models(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RegisteredModelsResponse:
    """Models in the workspaces this user belongs to.

    The registry is tenant-scoped like every other table: a model fitted on one
    workspace's outcomes must never be visible — let alone serve — from another.
    """
    member_workspaces = select(WorkspaceMember.workspace_id).where(
        WorkspaceMember.user_id == user.id
    )
    rows = list(
        (
            await db.execute(
                select(MLModel)
                .where(MLModel.workspace_id.in_(member_workspaces))
                .order_by(MLModel.task.asc(), MLModel.version.desc())
            )
        ).scalars()
    )
    return RegisteredModelsResponse(
        models=[
            RegisteredModel(
                id=model.id,
                task=model.task,
                version=model.version,
                status=model.status,
                artifact_kind=model.artifact_kind,
                feature_version=model.feature_version,
                gate_passed=model.gate_passed,
                metrics=model.metrics or {},
                baselines=model.baselines or {},
                trained_at=model.trained_at,
                promoted_at=model.promoted_at,
            )
            for model in rows
        ]
    )
