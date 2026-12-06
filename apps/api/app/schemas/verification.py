"""API contracts for the Academic Verification Engine.

Response shapes mirror the persisted rows. The rubric payload carries an
explicit ``estimated`` flag everywhere a score appears: StudyOS never presents
its estimate as an instructor grade.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import VerificationRunStatus, VerificationTrigger


class VerificationTriggerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: str = Field(
        default="FULL",
        description="FULL, ARTIFACT (with artifact_ids) or REQUIREMENT (with requirement_ids).",
    )
    artifact_ids: list[UUID] = Field(default_factory=list)
    requirement_ids: list[UUID] = Field(default_factory=list)
    re_verification_of: UUID | None = None
    idempotency_key: str | None = Field(default=None, max_length=100)


class VerificationRunSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    assignment_id: UUID
    status: VerificationRunStatus
    scope_kind: str
    trigger: VerificationTrigger
    verdict: str | None
    completion_percentage: int
    created_at: datetime
    finished_at: datetime | None
    previous_run_id: UUID | None = None


class VerificationFindingResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    validator: str
    level: str
    severity: str
    title: str
    description: str
    recommendation: str | None
    requirement_codes: list[Any] | None
    artifact_ids: list[Any] | None
    heuristic: bool


class VerificationEvidenceResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    validator: str
    kind: str
    source: str
    method: str
    status: str
    content: str


class RequirementVerificationResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requirement_id: UUID
    code: str
    status: str
    explanation: str


class RubricEvaluationResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    criterion_id: UUID
    status: str
    score: float | None = Field(
        description="Normalised 0–1 estimate. None means 'no evidence', never 'zero'."
    )
    justification: str
    improvement: str | None


class CriterionGap(BaseModel):
    """One rubric criterion's distance from full credit.

    ``actionable`` is false for ``UNVERIFIED``: no evidence is a gap in
    verification, not a failed criterion, and the learning loop never turns it
    into a remediation task as though the work had been judged and found wanting.
    """

    model_config = ConfigDict(extra="ignore")

    criterion_id: UUID | None = None
    title: str
    weight: float | None = None
    status: str
    score: float | None = Field(
        description="Normalised 0–1 estimate. None means 'no evidence', never 'zero'."
    )
    justification: str = ""
    improvement: str | None = None
    requirement_codes: list[str] = Field(default_factory=list)
    requirement_keys: list[str] = Field(default_factory=list)
    actionable: bool = False


class RequirementGap(BaseModel):
    """One requirement verdict, with the planning-contract key when derivable."""

    model_config = ConfigDict(extra="ignore")

    requirement_id: UUID
    code: str
    title: str | None = None
    status: str
    explanation: str = ""
    contract_key: str | None = None
    actionable: bool = False


class FindingGap(BaseModel):
    """A high-severity finding, kept separate from criterion scores."""

    model_config = ConfigDict(extra="ignore")

    id: UUID
    validator: str
    severity: str
    title: str
    recommendation: str | None = None
    requirement_codes: list[str] = Field(default_factory=list)
    heuristic: bool = False


class VerificationGapReport(BaseModel):
    """Structured, traceable gaps for the learning loop.

    This is a *read* of persisted verification results. It adds no score and no
    judgement of its own: every number here came from a validator or the rubric
    estimator, and every action is linked to the requirement code that produced
    it. That constraint is what makes it safe to drive re-planning.
    """

    model_config = ConfigDict(extra="ignore")

    run_id: UUID
    assignment_id: UUID
    verdict: str | None = None
    completion_percentage: int = 0
    has_actionable_gaps: bool = False
    gap_count: int = 0
    criteria: list[CriterionGap] = Field(default_factory=list)
    requirements: list[RequirementGap] = Field(default_factory=list)
    findings: list[FindingGap] = Field(default_factory=list)
    summary: str = ""
    limitations: list[str] = Field(default_factory=list)


class VerificationReportResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    assignment_id: UUID
    status: VerificationRunStatus
    scope_kind: str
    trigger: VerificationTrigger
    verdict: str | None
    completion_percentage: int
    summary: dict[str, Any]
    findings: list[VerificationFindingResponse]
    evidence: list[VerificationEvidenceResponse]
    requirements: list[RequirementVerificationResponse]
    rubric: list[RubricEvaluationResponse]
    previous_run_id: UUID | None
    comparison: dict[str, Any] | None = None
    #: Gaps for the learning loop. Present only for a completed run; a run that
    #: did not finish has no verdict worth planning from.
    gaps: VerificationGapReport | None = None
    #: Server-built, validation-safe UI blocks for the Dynamic Agent Workspace.
    ui: dict[str, Any] | None = None


class VerificationRunListResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: list[VerificationRunSummaryResponse]
    total: int
