"""Turn verification gaps into deterministic plan tasks.

The learning loop must not be a second planner with a model of its own. It reads
the verdicts the verification engine already produced and adds *traceable* work:
a task whose ``related_requirements`` names the contract key behind the failing
criterion, and whose acceptance criterion is "a new verification run no longer
reports this". No score is invented, and no failed criterion is silently
translated into a confident instruction.

The model is still free to propose a plan; these tasks are added afterwards so
the gap is covered whether or not the model addressed it. That ordering is the
same guarantee the deterministic planner gives everywhere else: the student gets
a sound plan even when the model does not cooperate.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from app.models.enums import AcademicTaskPriority, AcademicTaskType, EffortLevel
from app.schemas.analysis import PlanningContractResponse
from app.schemas.planning import (
    MAX_MILESTONES,
    PlannedMilestone,
    PlannedTask,
    PlannedVerificationPoint,
    PlannerOutput,
)
from app.schemas.verification import CriterionGap, VerificationGapReport

#: A plan that tries to fix everything at once is not a plan. The cap keeps the
#: added work reviewable and leaves room for the student's own judgement.
MAX_REMEDIATION_TASKS = 8

#: Per-task estimate. Remediation is a focused revision pass, not a rewrite, and
#: the label is an estimate like every other minute figure in a plan.
_REMEDIATION_MINUTES = 45
_REMEDIATION_MAX_MINUTES = 60


#: Verification gaps can only be acted on if the requirement exists in the
#: contract the new plan is built from. Anything else is reported, not guessed.
@dataclass(slots=True)
class RemediationOutcome:
    """What was added, and which recorded gaps it responds to."""

    criteria: list[CriterionGap] = field(default_factory=list)
    task_keys: list[str] = field(default_factory=list)
    requirement_codes: list[str] = field(default_factory=list)
    summary: str = ""


def apply_remediation(
    plan: PlannerOutput,
    contract: PlanningContractResponse,
    gaps: VerificationGapReport,
    *,
    max_task_count: int = 60,
) -> RemediationOutcome:
    """Append remediation tasks for the gap report's actionable items.

    Mutates ``plan`` in place because the caller owns the candidate and validates
    it immediately afterwards. Returns the structured record the plan payload
    keeps, so the response can explain the version without re-reading the
    verification history.
    """
    contract_keys = {item.key for item in contract.requirements}
    key_by_code = {
        (item.source_reference or "").upper(): item.key
        for item in contract.requirements
        if item.source_reference
    }

    taken_task_keys = {task.key for task in plan.tasks}
    taken_milestone_keys = {milestone.key for milestone in plan.milestones}
    taken_point_keys = {point.key for point in plan.verification_points}
    used_titles = {task.title.casefold() for task in plan.tasks}
    targeted_requirements: set[str] = set()
    added: list[PlannedTask] = []

    def next_task_key() -> str:
        index = 1
        while f"X{index}" in taken_task_keys:
            index += 1
        key = f"X{index}"
        taken_task_keys.add(key)
        return key

    def next_milestone_key() -> str:
        index = 1
        while f"V{index}" in taken_milestone_keys:
            index += 1
        key = f"V{index}"
        taken_milestone_keys.add(key)
        return key

    def next_point_key() -> str:
        index = 1
        while f"VP{index}" in taken_point_keys:
            index += 1
        key = f"VP{index}"
        taken_point_keys.add(key)
        return key

    def prerequisites_for(keys: Iterable[str]) -> list[str]:
        wanted = set(keys)
        if not wanted:
            return []
        return sorted(
            {task.key for task in plan.tasks if wanted.intersection(task.related_requirements)}
        )

    def add(
        *,
        title: str,
        description: str,
        requirement_keys: Sequence[str],
        acceptance: Sequence[str],
        priority: AcademicTaskPriority,
    ) -> PlannedTask | None:
        clean_title = title.strip()[:300]
        if not clean_title or clean_title.casefold() in used_titles:
            return None
        if len(plan.tasks) + len(added) >= max_task_count:
            return None
        valid_keys = [key for key in requirement_keys if key in contract_keys]
        task = PlannedTask(
            key=next_task_key(),
            title=clean_title,
            description=description.strip()[:2000],
            type=AcademicTaskType.REVISE,
            priority=priority,
            estimated_effort=EffortLevel.LOW,
            min_minutes=_REMEDIATION_MINUTES,
            max_minutes=_REMEDIATION_MAX_MINUTES,
            depends_on=prerequisites_for(valid_keys),
            related_requirements=valid_keys,
            acceptance_criteria=[item[:500] for item in acceptance if item][:8],
        )
        plan.tasks.append(task)
        used_titles.add(clean_title.casefold())
        for key in valid_keys:
            targeted_requirements.add(key)
        added.append(task)
        return task

    addressed_criteria: list[CriterionGap] = []
    for criterion in gaps.criteria:
        if not criterion.actionable or len(added) >= MAX_REMEDIATION_TASKS:
            continue
        keys = [key for key in criterion.requirement_keys if key in contract_keys]
        for code in criterion.requirement_codes:
            key = key_by_code.get(code.upper())
            if key:
                keys.append(key)
        keys = list(dict.fromkeys(keys))
        improvement = (criterion.improvement or "").strip()
        task = add(
            title=f"Close the gap on: {criterion.title}",
            description=(
                improvement
                or f"Revisit the work behind “{criterion.title}” and correct what "
                "verification recorded as failing or partial."
            ),
            requirement_keys=keys,
            acceptance=[
                f"A new verification run no longer reports “{criterion.title}” as "
                "failing or partial."
            ],
            priority=(
                AcademicTaskPriority.HIGH
                if criterion.status == "FAILED" or (criterion.score or 1.0) < 0.5
                else AcademicTaskPriority.MEDIUM
            ),
        )
        if task is not None:
            addressed_criteria.append(criterion)

    for requirement in gaps.requirements:
        if not requirement.actionable or len(added) >= MAX_REMEDIATION_TASKS:
            continue
        key = requirement.contract_key or key_by_code.get(requirement.code.upper())
        if key is None or key in targeted_requirements:
            continue
        title = requirement.title or requirement.code
        add(
            title=f"Revisit {requirement.code}: {title}",
            description=(
                requirement.explanation.strip()
                or f"Produce the evidence that satisfies {requirement.code}."
            ),
            requirement_keys=[key],
            acceptance=[f"A new verification run marks {requirement.code} as VERIFIED."],
            priority=AcademicTaskPriority.HIGH,
        )

    for finding in gaps.findings:
        if len(added) >= MAX_REMEDIATION_TASKS:
            break
        keys = [
            key_by_code[code.upper()]
            for code in finding.requirement_codes
            if code.upper() in key_by_code
        ]
        keys = [key for key in dict.fromkeys(keys) if key not in targeted_requirements]
        add(
            title=f"Resolve: {finding.title}",
            description=(
                finding.recommendation.strip()
                if finding.recommendation
                else f"Address the finding “{finding.title}” ({finding.severity})."
            ),
            requirement_keys=keys,
            acceptance=[f"A new verification run no longer reports: {finding.title}"],
            priority=AcademicTaskPriority.HIGH,
        )

    if not added:
        return RemediationOutcome(
            summary=(
                "The verification gaps were not added as tasks because the plan "
                "already covers them or has reached its task limit."
            )
        )

    added_keys = [task.key for task in added]
    if len(plan.milestones) < MAX_MILESTONES:
        plan.milestones.append(
            PlannedMilestone(
                key=next_milestone_key(),
                title="Close verification gaps",
                description=(
                    f"Work added in response to verification run {gaps.run_id}. "
                    "The milestone is reached when a new verification run no longer "
                    "reports these gaps."
                ),
                task_keys=added_keys,
            )
        )
    plan.verification_points.append(
        PlannedVerificationPoint(
            key=next_point_key(),
            title="Re-run verification",
            description=(
                "Run verification again after the remediation tasks. This version "
                "is complete when the recorded gaps are no longer reported."
            ),
            method="AUTOMATED",
            task_keys=added_keys,
            related_requirements=sorted(targeted_requirements),
        )
    )

    requirement_codes = sorted(
        {code for key in targeted_requirements for code in _codes_for_key(key, contract)}
    )
    summary = (
        f"Added {len(added)} remediation task(s) from verification run {gaps.run_id}: "
        f"{len(addressed_criteria)} criterion/criteria and "
        f"{len(gaps.findings)} high-severity finding(s) were actionable."
    )
    plan.summary = (plan.summary.rstrip() + " " + summary).strip()[:4000]
    return RemediationOutcome(
        criteria=addressed_criteria,
        task_keys=added_keys,
        requirement_codes=requirement_codes,
        summary=summary,
    )


def _codes_for_key(key: str, contract: PlanningContractResponse) -> list[str]:
    return [
        item.source_reference
        for item in contract.requirements
        if item.key == key and item.source_reference
    ]
