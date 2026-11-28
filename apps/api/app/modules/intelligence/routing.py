"""Measured model-routing advice.

The existing router is a deterministic decision list and stays that way. This
module adds one optional input to it: when a workspace has actually run enough
work on both tiers for a comparable category, the observed success rates can
outrank the complexity heuristic.

The constraints are deliberate and conservative:

* Advice is only produced with at least :data:`MIN_RUNS_PER_TIER` completed runs
  on *each* tier for the category. Below that the difference is noise.
* Advice is only applied when the student chose ``AUTO``. An explicit ``FAST``
  or ``DEEP`` preference is never silently overridden.
* A cheaper tier is only recommended when it is at least as reliable as the
  advanced tier and clears an absolute reliability floor. Cost never wins a
  trade against correctness.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.registry import ModelRegistry, ModelSelection
from app.models import AgentRun, AnalysisClassification, Assignment, AssignmentAnalysis
from app.models.enums import (
    AgentRunStatus,
    AIMode,
    ClassificationKind,
    ModelTier,
)

MIN_RUNS_PER_TIER: Final[int] = 20
#: The success-rate gap that counts as a real difference rather than noise.
MIN_MEANINGFUL_GAP: Final[float] = 0.05
#: A cheaper tier must still be this reliable in absolute terms.
MIN_EFFICIENT_RELIABILITY: Final[float] = 0.90

_COMPLETED: Final[str] = AgentRunStatus.COMPLETED.value
_FAILED: Final[str] = AgentRunStatus.FAILED.value


@dataclass(frozen=True, slots=True)
class TierPerformance:
    tier: str
    runs: int
    successes: int
    success_rate: float
    average_duration_ms: float | None

    @property
    def comparable(self) -> bool:
        return self.runs >= MIN_RUNS_PER_TIER


@dataclass(frozen=True, slots=True)
class RoutingAdvice:
    category: str
    recommended_tier: ModelTier | None
    reason: str
    confidence: float
    performance: dict[str, Any]

    @property
    def is_actionable(self) -> bool:
        return self.recommended_tier is not None


async def gather_tier_performance(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    assignment_types: tuple[str, ...],
) -> dict[str, TierPerformance]:
    """Aggregate completed and failed runs per tier for a category."""
    scoring_statuses = (_COMPLETED, _FAILED)
    statement = (
        select(
            AgentRun.model_tier,
            AgentRun.status,
            func.count(),
            func.avg(AgentRun.duration_ms),
        )
        .join(Assignment, Assignment.id == AgentRun.assignment_id)
        .where(
            Assignment.workspace_id == workspace_id,
            AgentRun.assignment_id.in_(
                select(AssignmentAnalysis.assignment_id)
                .join(
                    AnalysisClassification,
                    AnalysisClassification.analysis_id == AssignmentAnalysis.id,
                )
                .where(
                    AssignmentAnalysis.assignment_id.is_not(None),
                    AnalysisClassification.kind == ClassificationKind.TYPE.value,
                    AnalysisClassification.value.in_(assignment_types),
                )
            ),
            AgentRun.model_tier.is_not(None),
            AgentRun.status.in_(scoring_statuses),
        )
        .group_by(AgentRun.model_tier, AgentRun.status)
    )
    rows = list((await db.execute(statement)).all())

    totals: dict[str, dict[str, float]] = {}
    for tier, status, count, average_duration in rows:
        if tier is None:
            continue
        bucket = totals.setdefault(tier, {"runs": 0.0, "successes": 0.0, "duration": 0.0})
        bucket["runs"] += int(count)
        if status == _COMPLETED:
            bucket["successes"] += int(count)
        if average_duration is not None:
            bucket["duration"] = float(average_duration)

    performance: dict[str, TierPerformance] = {}
    for tier, bucket in totals.items():
        runs = int(bucket["runs"])
        successes = int(bucket["successes"])
        performance[tier] = TierPerformance(
            tier=tier,
            runs=runs,
            successes=successes,
            success_rate=(successes / runs) if runs else 0.0,
            average_duration_ms=bucket["duration"] or None,
        )
    return performance


async def measured_routing_advice(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    assignment_types: tuple[str, ...],
) -> RoutingAdvice:
    types = tuple(sorted({value for value in assignment_types if value})) or ("UNKNOWN",)
    category = "+".join(types)
    performance = await gather_tier_performance(
        db, workspace_id=workspace_id, assignment_types=types
    )
    efficient = performance.get(ModelTier.EFFICIENT.value)
    advanced = performance.get(ModelTier.ADVANCED.value)
    evidence = {
        "category": category,
        "min_runs_per_tier": MIN_RUNS_PER_TIER,
        "efficient": _as_dict(efficient),
        "advanced": _as_dict(advanced),
    }

    if efficient is None or advanced is None or not efficient.comparable or not advanced.comparable:
        return RoutingAdvice(
            category=category,
            recommended_tier=None,
            reason=(
                "Not enough measured runs on both tiers to compare them; the "
                "complexity rule still decides."
            ),
            confidence=0.0,
            performance=evidence,
        )

    gap = advanced.success_rate - efficient.success_rate
    evidence["success_gap_advanced_minus_efficient"] = round(gap, 4)

    if gap > MIN_MEANINGFUL_GAP:
        return RoutingAdvice(
            category=category,
            recommended_tier=ModelTier.ADVANCED,
            reason=(
                f"On this category the advanced model completed {advanced.success_rate:.0%} "
                f"of {advanced.runs} runs versus {efficient.success_rate:.0%} of "
                f"{efficient.runs}. Quality gap exceeds the noise threshold."
            ),
            confidence=min(0.9, 0.5 + abs(gap)),
            performance=evidence,
        )

    if (
        efficient.success_rate >= advanced.success_rate
        and efficient.success_rate >= MIN_EFFICIENT_RELIABILITY
    ):
        return RoutingAdvice(
            category=category,
            recommended_tier=ModelTier.EFFICIENT,
            reason=(
                f"The efficient model completed {efficient.success_rate:.0%} of "
                f"{efficient.runs} runs versus {advanced.success_rate:.0%} of "
                f"{advanced.runs}, so the cheaper tier is not a quality trade-off here."
            ),
            confidence=min(0.9, 0.5 + abs(gap)),
            performance=evidence,
        )

    return RoutingAdvice(
        category=category,
        recommended_tier=None,
        reason=(
            "Measured success rates are too close to justify changing the "
            "complexity-based decision."
        ),
        confidence=0.0,
        performance=evidence,
    )


def _as_dict(performance: TierPerformance | None) -> dict[str, Any] | None:
    if performance is None:
        return None
    return {
        "tier": performance.tier,
        "runs": performance.runs,
        "successes": performance.successes,
        "success_rate": round(performance.success_rate, 4),
        "average_duration_ms": performance.average_duration_ms,
        "comparable": performance.comparable,
    }


def apply_measured_advice(
    selection: ModelSelection, advice: RoutingAdvice, registry: ModelRegistry
) -> ModelSelection:
    """Return a selection adjusted by measured advice, or the original.

    Explicit modes are left untouched: a student who asked for ``DEEP`` has made
    a decision that an aggregate success rate is not entitled to reverse.
    """
    target = advice.recommended_tier
    if target is None or target is selection.tier:
        return selection
    if selection.ai_mode is not AIMode.AUTO or selection.overridden:
        return selection
    return replace(
        selection,
        tier=target,
        model=registry.model_for(target),
        reason=f"{selection.reason} Measured outcomes changed the tier: {advice.reason}",
        confidence=max(selection.confidence, advice.confidence),
    )
