"""API shapes for the intelligence layer.

These are read-only projections of recorded predictions. A field that was not
measured is ``None`` rather than a default that could be mistaken for a value.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class InsightEstimate(BaseModel):
    kind: str
    minutes: float | None = None
    low_minutes: float | None = None
    high_minutes: float | None = None
    probability: float | None = None
    low: float | None = None
    high: float | None = None
    predicted_failure: bool | None = None
    confidence: float | None = None
    source: str
    model_version: str
    explanation: str
    sample_count: int | None = None
    recorded_at: datetime


class TaskInsight(BaseModel):
    task_id: UUID
    task_key: str
    title: str
    duration: InsightEstimate | None = None
    failure: InsightEstimate | None = None


class AssignmentInsightsResponse(BaseModel):
    available: bool
    reason: str | None = None
    run_id: UUID | None = None
    recorded_at: datetime | None = None
    tasks: list[TaskInsight] = Field(default_factory=list)
    disclaimer: str = (
        "These are estimates with stated uncertainty, not guarantees. They are "
        "derived from task structure and recorded execution history in this "
        "workspace; no personal attributes are used."
    )


class RegisteredModel(BaseModel):
    id: UUID
    task: str
    version: int
    status: str
    artifact_kind: str
    feature_version: str
    gate_passed: bool
    metrics: dict[str, object] = Field(default_factory=dict)
    baselines: dict[str, object] = Field(default_factory=dict)
    trained_at: datetime | None = None
    promoted_at: datetime | None = None


class RegisteredModelsResponse(BaseModel):
    models: list[RegisteredModel] = Field(default_factory=list)
