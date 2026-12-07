"""The agent runtime service: lifecycle, execution loop and persistence.

This is where the pieces meet. The rules it exists to enforce:

* **A run works an approved plan, and only that.** A run binds the exact plan
  version at creation, so "what was I supposed to do" stays answerable even after
  the plan is regenerated.
* **The loop is bounded.** Every iteration checks the iteration, cost and artifact
  budgets *before* doing work, so a bad run stops with an explanation instead of
  discovering its cost later.
* **One run, one writer.** :func:`claim_step` advances ``lock_version`` with a
  compare-and-swap that is committed before any provider call, so exactly one
  writer holds an iteration and no lock is held while the model is thinking. The
  version is also what sequences the event log.
* **Every step is recorded before it is acted on.** Events, decisions and
  executions are persisted in the same transaction as the state change they
  describe, so a crash can never leave the activity feed disagreeing with the
  run's status.
* **Failures are classified, not stringly-compared.** The category decides
  whether a retry is permitted at all.

The provider is injected. In production it is whatever ``ModelRouter`` selects;
in tests it is the mock, which makes the whole loop exercisable offline.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, cast
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ai import LLMError, LLMTimeoutError
from app.ai.errors import LLMUnavailableError
from app.ai.prompts.agent import build_decision_request, build_execution_request
from app.ai.provider import LLMProvider, LLMRequest, LLMResponse, approximate_tokens
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import logger
from app.models import (
    AcademicWorkPlan,
    AgentArtifact,
    AgentCheckpoint,
    AgentDecision,
    AgentEvent,
    AgentRun,
    AgentTaskExecution,
    AgentToolInvocation,
    Assignment,
    PlanTask,
    PlanTaskDependency,
    PlanTaskRequirement,
    User,
    WorkspaceMember,
)
from app.models.enums import (
    AcademicTaskStatus,
    AgentAction,
    AgentArtifactOwnership,
    AgentArtifactStatus,
    AgentArtifactType,
    AgentCheckpointStatus,
    AgentCheckpointType,
    AgentEventType,
    AgentExecutionStatus,
    AgentFailureCategory,
    AgentRunMode,
    AgentRunStatus,
    AgentToolInvocationStatus,
    AgentToolStatus,
    AuditEventType,
    ComplexityLevel,
)
from app.modules.agent.context import AgentContext, assemble_context
from app.modules.agent.decisions import (
    DecisionContext,
    DecisionRejected,
    TaskView,
    parse_decision,
    validate_permissions,
    validate_semantics,
)
from app.modules.agent.executors import (
    ArtifactDraft,
    ExecutionRequest,
    ExecutionResult,
    ExecutorRegistry,
    artifact_type_for_task,
    parse_execution_output,
)
from app.modules.agent.limits import (
    AgentLimits,
    BudgetExceeded,
    assert_artifact_budget,
    assert_cost_budget,
    assert_input_token_budget,
    assert_iteration_budget,
    assert_priced_model,
    assert_token_budget,
    assert_tool_run_budget,
    estimate_step_cost,
    may_retry,
)
from app.modules.agent.ml import PredictorRegistry, advise
from app.modules.agent.policy import DEFAULT_POLICY
from app.modules.agent.selection import (
    Selection,
    TaskNode,
    approval_required_keys,
    build_nodes,
    progress,
    select_next_task,
)
from app.modules.agent.state_machine import (
    AWAITING_PERSON,
    RESUMABLE_STATUSES,
    TERMINAL_STATUSES,
    assert_transition,
    parse_status,
)
from app.modules.agent.tools import (
    DEFAULT_GRANTED_PERMISSIONS,
    DEFAULT_TOOLS,
    ToolContext,
    ToolNotRegisteredError,
    ToolPermissionError,
    ToolRegistry,
    ToolResult,
    invoke_tool,
)
from app.modules.agent.ui import build_artifact_ui, build_checkpoint_ui
from app.modules.agent.workers import DEFAULT_WORKER_REGISTRY, WorkerRegistry
from app.modules.assignments.service import load_owned_assignment
from app.modules.execution.external_agent import build_external_agent
from app.modules.execution.gateway import ExecutionGateway
from app.modules.observability.service import redact_dict
from app.modules.planning import service as planning_service
from app.modules.planning.complexity import ComplexityScore
from app.services.events import record_audit
from app.storage import get_storage

settings = get_settings()

#: Drafts one task may accumulate in a single run before the runtime stops and
#: asks the student. Two is enough for "first pass, then fix what I found"; past
#: that, another pass is usually a sign the task is under-specified rather than
#: that the model is getting closer.
MAX_REVISIONS_PER_TASK = 2


# ---------------------------------------------------------------------------
# Outcome of one step
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StepOutcome:
    """What one loop iteration did.

    Returned rather than logged so the caller (the HTTP layer, or a test) can see
    exactly how far a run got without reading the event stream.
    """

    #: ``ADVANCED`` means the loop should iterate again; every other value is a
    #: stop condition with its own reason.
    kind: str
    run_status: AgentRunStatus
    detail: str = ""
    task_key: str | None = None
    artifact_id: UUID | None = None
    checkpoint_id: UUID | None = None
    decision_action: AgentAction | None = None


#: Categories worth retrying. Everything else is either a student problem or a
#: bug, and retrying a bug just burns the budget three times.
RETRYABLE: frozenset[AgentFailureCategory] = frozenset(
    {
        AgentFailureCategory.TRANSIENT_PROVIDER,
        AgentFailureCategory.RATE_LIMITED,
        AgentFailureCategory.VALIDATION_ERROR,
    }
)


def run_idempotency_key(assignment_id: UUID, plan_id: UUID | None, key: str | None) -> str:
    """Deterministic key for a start request.

    A client-supplied key is folded together with the plan version so the same
    key against a *different* plan is a different run — otherwise re-running a
    regenerated plan would be silently ignored as a duplicate.
    """
    payload = f"{assignment_id}:{plan_id}:{key or 'default'}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:64]


# ---------------------------------------------------------------------------
# Loading and ownership
# ---------------------------------------------------------------------------


async def load_owned_run(
    assignment_id: UUID, run_id: UUID, user_id: UUID, db: AsyncSession
) -> AgentRun:
    """Load a run the caller owns, or 404.

    404 rather than 403, matching every other load path in the product: a run id
    belonging to someone else must not be distinguishable from one that does not
    exist.
    """
    result = await db.execute(
        select(AgentRun)
        .join(Assignment, Assignment.id == AgentRun.assignment_id)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Assignment.workspace_id)
        .where(
            AgentRun.id == run_id,
            AgentRun.assignment_id == assignment_id,
            WorkspaceMember.user_id == user_id,
        )
    )
    run = result.scalar_one_or_none()
    if run is None:
        raise AppError(404, "AGENT_RUN_NOT_FOUND", "Agent run not found.")
    return run


async def latest_run(assignment_id: UUID, db: AsyncSession) -> AgentRun | None:
    stmt = (
        select(AgentRun)
        .where(AgentRun.assignment_id == assignment_id)
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    )
    return cast("AgentRun | None", await db.scalar(stmt))


async def load_owned_run_by_id(run_id: UUID, user_id: UUID, db: AsyncSession) -> AgentRun:
    """Load a run the caller owns by run id alone, or 404.

    The run-scoped form of :func:`load_owned_run`, for the documented
    ``/api/v1/agent/runs/{runId}`` shape where the assignment is not in the path.
    Ownership is still enforced through the run's assignment, so a run id
    belonging to someone else is indistinguishable from one that does not exist.
    """
    stmt = (
        select(AgentRun)
        .join(Assignment, Assignment.id == AgentRun.assignment_id)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Assignment.workspace_id)
        .where(AgentRun.id == run_id, WorkspaceMember.user_id == user_id)
    )
    run = await db.scalar(stmt)
    if run is None:
        raise AppError(404, "AGENT_RUN_NOT_FOUND", f"No agent run with id {run_id}.")
    return run


async def recent_runs(assignment_id: UUID, db: AsyncSession, *, limit: int = 20) -> list[AgentRun]:
    """An assignment's runs, newest first, with their collections loaded.

    A list view does not need the per-task detail rows, so it avoids the queries
    ``load_run_detail`` makes. The summary still carries progress and the pending
    checkpoint, because those are what a list has to show to be useful.
    """
    stmt = (
        select(AgentRun)
        .where(AgentRun.assignment_id == assignment_id)
        .order_by(AgentRun.created_at.desc())
        .limit(limit)
        .options(*RUN_LOADERS)
    )
    return list(await db.scalars(stmt))


async def load_run_summary(run: AgentRun, db: AsyncSession) -> Any:
    """The part of a run a list view needs: no per-task detail rows.

    Returns the response model rather than a dict so the list endpoint's declared
    type is checked here instead of by the client.
    """
    from app.schemas.agent import AgentProgressResponse, AgentRunResponse

    status = parse_status(run.status)
    pending = next(
        (c for c in run.checkpoints if c.status == AgentCheckpointStatus.PENDING.value),
        None,
    )
    counts = None
    if run.plan_id is not None:
        plan = await db.get(AcademicWorkPlan, run.plan_id)
        if plan is not None:
            counts = progress(await _task_nodes(db, plan))
    payload = AgentRunResponse(
        id=run.id,
        assignment_id=run.assignment_id,
        plan_id=run.plan_id,
        plan_version=run.plan_version,
        status=status,
        mode=AgentRunMode(run.mode),
        paused_reason=run.paused_reason,
        error_code=run.error_code,
        error_message=run.error_message,
        error_category=AgentFailureCategory(run.error_category) if run.error_category else None,
        model=run.model,
        model_tier=run.model_tier,
        routing_reason=run.routing_reason,
        iteration_count=run.iteration_count,
        max_iterations=run.max_iterations,
        max_cost=float(run.max_cost),
        estimated_cost=float(run.estimated_cost),
        token_usage=run.token_usage,
        started_at=run.started_at,
        completed_at=run.completed_at,
        duration_ms=run.duration_ms,
        created_at=run.created_at,
        updated_at=run.updated_at,
        progress=AgentProgressResponse(**counts) if counts else None,
        awaiting_checkpoint_id=pending.id if pending else None,
        can_resume=status in RESUMABLE_STATUSES,
        can_retry=status is AgentRunStatus.FAILED,
    )
    return payload


async def active_run(assignment_id: UUID, db: AsyncSession) -> AgentRun | None:
    """A run that currently owns the assignment, if any.

    Exactly one may exist. Two live runs against one plan would race on task
    status, so starting a second is refused rather than reconciled.
    """
    live = (AgentRunStatus.RUNNING.value, AgentRunStatus.STARTING.value)
    waiting = (
        AgentRunStatus.WAITING_FOR_USER.value,
        AgentRunStatus.PAUSED.value,
        AgentRunStatus.BLOCKED.value,
    )
    stmt = (
        select(AgentRun)
        .where(
            AgentRun.assignment_id == assignment_id,
            AgentRun.status.in_([*live, *waiting]),
        )
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    )
    return cast("AgentRun | None", await db.scalar(stmt))


async def count_runs(assignment_id: UUID, db: AsyncSession) -> int:
    return (
        await db.scalar(
            select(func.count())
            .select_from(AgentRun)
            .where(AgentRun.assignment_id == assignment_id)
        )
    ) or 0


async def find_idempotent_run(assignment_id: UUID, key: str, db: AsyncSession) -> AgentRun | None:
    stmt = select(AgentRun).where(
        AgentRun.assignment_id == assignment_id, AgentRun.idempotency_key == key
    )
    return cast("AgentRun | None", await db.scalar(stmt))


# ---------------------------------------------------------------------------
# Plan loading
# ---------------------------------------------------------------------------


async def _require_approved_plan(assignment_id: UUID, db: AsyncSession) -> AcademicWorkPlan:
    """Return the assignment's approved plan, or explain what is missing.

    An agent needs an approved plan. This is the single most important guard in
    the module: without it the agent would be improvising a schedule, which is
    exactly the thing Phase 4 exists to prevent.
    """
    plan = await planning_service.approved_plan(assignment_id, db)
    if plan is None:
        raise AppError(
            409,
            "AGENT_NO_APPROVED_PLAN",
            "Approve a plan before starting an agent run.",
            {"hint": "The agent executes a plan you reviewed and approved."},
        )
    if plan.is_stale:
        raise AppError(
            409,
            "AGENT_PLAN_STALE",
            "This plan is out of date because the assignment analysis changed.",
            {"hint": "Regenerate and approve a current plan first."},
        )
    return plan


async def _assignment_for_plan(plan: AcademicWorkPlan, db: AsyncSession) -> Assignment:
    assignment = await db.get(Assignment, plan.assignment_id)
    if assignment is None:  # pragma: no cover - FK guarantees the row exists
        raise AppError(409, "AGENT_ASSIGNMENT_MISSING", "The plan's assignment is missing.")
    return assignment


async def _task_nodes(db: AsyncSession, plan: AcademicWorkPlan) -> tuple[TaskNode, ...]:
    """Load the plan's tasks and dependency edges as a schedulable graph."""
    tasks = list(
        await db.scalars(
            select(PlanTask).where(PlanTask.plan_id == plan.id).order_by(PlanTask.position)
        )
    )
    edges = list(
        await db.execute(
            select(PlanTaskDependency.predecessor_id, PlanTaskDependency.successor_id).where(
                PlanTaskDependency.plan_id == plan.id
            )
        )
    )
    by_id = {t.id: t.key for t in tasks}
    predecessors: dict[str, list[str]] = {t.key: [] for t in tasks}
    for predecessor_id, successor_id in edges:
        predecessor = by_id.get(predecessor_id)
        successor = by_id.get(successor_id)
        if predecessor and successor:
            predecessors[successor].append(predecessor)
    return build_nodes(
        [
            TaskNode(
                key=t.key,
                status=t.status,
                priority=t.priority,
                position=t.position,
                type=t.type,
            )
            for t in tasks
        ],
        predecessors=predecessors,
    )


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


async def _workspace_for(db: AsyncSession, run: AgentRun) -> UUID | None:
    stmt = select(Assignment.workspace_id).where(Assignment.id == run.assignment_id)
    return cast("UUID | None", await db.scalar(stmt))


async def _audit_run(
    db: AsyncSession,
    run: AgentRun,
    user: User,
    event_type: AuditEventType,
    *,
    entity_type: str,
    entity_id: UUID | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record an audited step of a run, resolving the workspace from the assignment.

    Kept as one helper so every agent audit row carries the same fields; an audit
    trail with gaps in it answers fewer questions than having none would.
    """
    await record_audit(
        db,
        user_id=user.id,
        workspace_id=await _workspace_for(db, run),
        assignment_id=run.assignment_id,
        event_type=event_type,
        entity_type=entity_type,
        entity_id=entity_id if entity_id is not None else run.id,
        metadata=metadata,
    )


async def _append_event(
    db: AsyncSession,
    run: AgentRun,
    event_type: AgentEventType,
    summary: str,
    *,
    metadata: Mapping[str, Any] | None = None,
    task_id: UUID | None = None,
    execution_id: UUID | None = None,
    outcome: str | None = None,
    duration_ms: int | None = None,
    severity: str = "INFO",
    source_component: str = "agent.runtime",
) -> AgentEvent:
    """Append one user-safe event.

    Every append advances the run's version and uses it as the sequence, so the
    numbers are dense, strictly increasing and unique per run. The run row is
    locked for the duration of a step, so one writer at a time; the unique
    constraint on ``(run_id, sequence)`` is the backstop that turns a lost race
    into a loud failure instead of an event log that silently disagrees with
    itself.
    """
    run.lock_version = (run.lock_version or 0) + 1
    safe_metadata = redact_dict(dict(metadata or {}))
    event = AgentEvent(
        run_id=run.id,
        sequence=run.lock_version,
        event_type=event_type.value,
        summary=summary[:500],
        metadata_json=safe_metadata,
        task_id=task_id,
        execution_id=execution_id,
        assignment_id=run.assignment_id,
        workspace_id=await _workspace_for(db, run),
        correlation_id=safe_metadata.get("correlation_id"),
        causation_id=safe_metadata.get("causation_id"),
        trace_id=safe_metadata.get("trace_id"),
        severity=severity,
        source_component=source_component,
        outcome=outcome,
        duration_ms=duration_ms,
        schema_version=1,
    )
    db.add(event)
    await db.flush()
    return event


# ---------------------------------------------------------------------------
# Run creation
# ---------------------------------------------------------------------------


async def create_run(
    assignment_id: UUID,
    user: User,
    db: AsyncSession,
    *,
    mode: AgentRunMode = AgentRunMode.SUPERVISED,
    max_cost: float | None = None,
    idempotency_key: str | None = None,
) -> AgentRun:
    """Create a run over the assignment's approved plan.

    Creation does not execute. The run is created ``CREATED`` and the caller
    decides whether to start it, so "I set up a run" and "the agent started
    working" are separate, auditable events.
    """
    await load_owned_assignment(assignment_id, user.id, db)
    plan = await _require_approved_plan(assignment_id, db)

    key = run_idempotency_key(assignment_id, plan.id, idempotency_key)
    existing = await find_idempotent_run(assignment_id, key, db)
    if existing is not None:
        return existing

    live = await active_run(assignment_id, db)
    if live is not None:
        raise AppError(
            409,
            "AGENT_RUN_ACTIVE",
            "There is already a run in progress for this assignment.",
            {"run_id": str(live.id), "status": live.status},
        )

    limits = AgentLimits.from_settings(settings)
    ceiling = Decimal(str(settings.agent_max_cost_per_run))
    if max_cost is not None:
        requested = Decimal(str(max_cost))
        if requested > ceiling:
            raise AppError(
                422,
                "AGENT_COST_LIMIT_TOO_HIGH",
                f"The cost ceiling for one run is {ceiling}.",
                {"max_allowed": float(ceiling), "requested": float(requested)},
            )
        ceiling = requested

    run = AgentRun(
        assignment_id=assignment_id,
        plan_id=plan.id,
        # Frozen now. If the plan is regenerated later, this run still refers to
        # the schedule the student actually agreed to.
        plan_version=plan.version,
        status=AgentRunStatus.CREATED.value,
        mode=mode.value,
        max_iterations=limits.max_iterations,
        max_cost=ceiling,
        # Snapshotted with the rest of the budget. A resumed run must be judged by
        # the rules it started under; see ``AgentLimits`` and migration 0008.
        max_tokens=limits.max_tokens_per_run,
        max_output_tokens_per_step=limits.max_output_tokens_per_step,
        max_input_tokens_per_step=limits.max_input_tokens_per_step,
        estimated_cost=Decimal("0"),
        idempotency_key=key,
        triggered_by_id=user.id,
    )
    db.add(run)
    try:
        await db.flush()
    except IntegrityError as exc:
        # Lost a race with a concurrent identical start. Return the winner rather
        # than 500-ing on a request that was valid.
        await db.rollback()
        winner = await find_idempotent_run(assignment_id, key, db)
        if winner is None:
            raise AppError(409, "AGENT_RUN_CONFLICT", "Could not start a run right now.") from exc
        return winner

    await _append_event(
        db,
        run,
        AgentEventType.RUN_CREATED,
        f"Agent run created in {mode.value.lower()} mode.",
        metadata={"plan_id": str(plan.id), "plan_version": plan.version, "mode": mode.value},
    )
    workspace_id = await db.scalar(
        select(Assignment.workspace_id).where(Assignment.id == assignment_id)
    )
    await record_audit(
        db,
        user_id=user.id,
        workspace_id=workspace_id,
        assignment_id=assignment_id,
        event_type=AuditEventType.AGENT_RUN_CREATED,
        entity_type="agent_run",
        entity_id=run.id,
        metadata={"plan_version": plan.version, "mode": mode.value},
    )
    await db.flush()
    return run


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


def as_utc(value: datetime | None) -> datetime | None:
    """Interpret a naive datetime as UTC.

    SQLite stores ``DateTime(timezone=True)`` without an offset and hands it back
    naive, while PostgreSQL round-trips it correctly. Any timestamp read back from
    SQLite is therefore ambiguous, and comparing one against ``now(UTC)`` raises
    ``TypeError`` instead of producing an answer. Treating naive values as UTC is
    correct on both engines: that is the only timezone this application ever
    writes.

    This was latent rather than absent. It only became reachable once
    :func:`claim_step` began committing and refreshing the run mid-loop, which
    is the first time these objects were ever re-read from the database instead
    of being carried in memory from the writer that created them.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _elapsed_ms(since: datetime | None) -> int | None:
    started = as_utc(since)
    if started is None:
        return None
    return int((datetime.now(UTC) - started).total_seconds() * 1000)


def _limits_for(run: AgentRun) -> AgentLimits:
    """Rebuild the run's own budget.

    From the run row rather than from settings: a run's limits are the ones it
    started with, so a config reload cannot change a run's rules mid-flight.
    """
    return AgentLimits(
        max_iterations=run.max_iterations,
        max_task_attempts=settings.agent_max_task_attempts,
        max_consecutive_failures=settings.agent_max_consecutive_failures,
        max_cost_per_run=Decimal(str(run.max_cost)),
        max_cost_per_step=Decimal(str(settings.agent_max_cost_per_step)),
        max_output_tokens_per_step=run.max_output_tokens_per_step,
        max_input_tokens_per_step=run.max_input_tokens_per_step,
        max_tokens_per_run=run.max_tokens,
        step_timeout_seconds=settings.agent_step_timeout_seconds,
        max_artifacts=settings.agent_max_artifacts,
        retry_backoff_seconds=settings.agent_retry_backoff_seconds,
        checkpoint_ttl_seconds=settings.agent_checkpoint_ttl_seconds,
        max_tool_calls_per_step=settings.agent_max_tool_calls_per_step,
        max_tool_calls_per_run=settings.agent_max_tool_calls_per_run,
        decision_token_ratio=settings.agent_decision_token_ratio,
    )


async def _set_status(
    db: AsyncSession, run: AgentRun, target: AgentRunStatus, *, reason: str | None = None
) -> None:
    """Move a run, rejecting anything not in the table.

    The authoritative status is re-read from the database before validation.
    The in-memory copy can be stale relative to another writer (the session is
    created with ``expire_on_commit=False``, so a student's concurrent pause or
    cancel never refreshes it); validating against it would let a failure path
    in the still-executing loop commit ``BLOCKED``/``FAILED`` over a
    just-committed ``CANCELLED``, silently resurrecting a run the student
    killed. If the stored status differs from our in-memory copy, the run has
    moved underneath us: raise :class:`RunClaimLost` so the worker treats it
    exactly like any other lost writer instead of corrupting state.
    """
    stored = await db.scalar(select(AgentRun.status).where(AgentRun.id == run.id))
    current = parse_status(run.status) if stored is None else parse_status(stored)
    if stored is not None and parse_status(run.status) is not current:
        raise RunClaimLost(
            f"run {run.id} status is now {current.value} in the database but "
            f"{run.status} in memory",
            run.id,
            run.lock_version or 0,
        )
    assert_transition(current, target)
    run.status = target.value
    if target in TERMINAL_STATUSES and run.completed_at is None:
        run.completed_at = datetime.now(UTC)
    if reason is not None:
        run.paused_reason = reason[:300]
    elif target in {AgentRunStatus.RUNNING, AgentRunStatus.STARTING}:
        run.paused_reason = None
        run.error_code = None
        run.error_message = None
        run.error_category = None
    # Agent Workspace bridge: a terminal run becomes a factual AGENT message in
    # any conversation bound to its assignment. Never raises into the state
    # transition; deduplicates per (run, terminal status).
    if target in TERMINAL_STATUSES:
        from app.modules.conversations import service as conversation_service

        await conversation_service.record_run_outcome(db, run)

        # ML intelligence: attach the observed duration/success to the estimates
        # recorded when the run started. Guarded so a modelling problem can never
        # turn a valid state transition into a failure.
        from app.modules.intelligence.orchestrator import resolve_run_outcomes

        await resolve_run_outcomes(db, run)


class RunClaimLost(RuntimeError):
    """Another writer advanced this run between our read and our claim.

    Not an ``AppError`` because no client caused it and none should be told
    about it: the recovery of whatever superseded us is the caller's job.

    Carries only the identity that was contended, for the log line. The status is
    not attached: ``parse_status`` deliberately refuses to guess a value it does
    not recognise, and after a lost claim the authoritative status is the one the
    *winner* wrote, which the caller re-reads from the database.
    """

    def __init__(self, message: str, run_id: UUID, expected: int) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.expected = expected


async def claim_step(run: AgentRun, db: AsyncSession) -> int:
    """Atomically reserve one iteration of *run*, and return the new version.

    Replaces a ``SELECT ... FOR UPDATE`` that was held for the whole run. That
    arrangement was the defect: the row lock stayed open across every provider
    call in the loop, so a 60-second step held a database connection and a row
    lock for 60 seconds, and the pool sized for short requests ran dry under
    exactly the workload that needed it most.

    An ``UPDATE ... WHERE lock_version = expected`` gives the same single-writer
    guarantee without a held lock, for two reasons. It is atomic, so exactly one
    concurrent writer can observe ``rowcount == 1``; and it is a single
    statement, so the claim is committed immediately by the caller rather than
    being pinned to a transaction that must stay open until the step finishes.

    The version is read back rather than assumed, because ``_append_event``
    advances it as a side effect and the next claim must compare against the
    committed value, not the one we guessed.
    """
    expected = run.lock_version or 0
    previous_iterations = run.iteration_count or 0
    run_id = run.id
    now = datetime.now(UTC)
    stmt = (
        update(AgentRun)
        .where(AgentRun.id == run.id, AgentRun.lock_version == expected)
        .values(
            lock_version=expected + 1,
            heartbeat_at=now,
            # Counted here rather than by the caller so the counter and the claim
            # cannot disagree. A separate increment would be a lost update waiting
            # to happen: two writers that both believed they held version N would
            # both add one to the same row.
            iteration_count=func.coalesce(AgentRun.iteration_count, 0) + 1,
        )
        .execution_options(synchronize_session=False)
    )
    result = await db.execute(stmt)
    if result.rowcount != 1:
        # ``run_id`` is captured above because the rollback expires every
        # attribute on ``run``, and reading one after that needs IO on a session
        # that is mid-teardown.
        await db.rollback()
        raise RunClaimLost(
            f"run {run_id} advanced past version {expected}", run_id, expected
        )

    # Commit the claim on its own so no lock or connection is held while the
    # provider runs.
    await db.commit()

    # Reflect the write onto the instance from what we know we wrote, rather than
    # re-reading it. A refresh would open a fresh transaction and leave one open
    # across the provider call, reintroducing exactly the pinning this function
    # exists to remove - and the values here are not guesses: the CAS proved
    # nobody else wrote, so we are the only writer and our own arithmetic is
    # authoritative.
    run.lock_version = expected + 1
    run.iteration_count = previous_iterations + 1
    run.heartbeat_at = now
    return expected + 1


async def start_run(run: AgentRun, user: User, db: AsyncSession) -> AgentRun:
    """Start a created run."""
    await _guarded_status(db, run, AgentRunStatus.STARTING)
    run.started_at = run.started_at or datetime.now(UTC)
    await _append_event(
        db, run, AgentEventType.RUN_STARTED, "Agent run started.", metadata={"mode": run.mode}
    )
    await _audit_run(db, run, user, AuditEventType.AGENT_RUN_STARTED, entity_type="agent_run")
    await db.flush()
    return run


async def _guarded_status(
    db: AsyncSession, run: AgentRun, target: AgentRunStatus, *, reason: str | None = None
) -> None:
    """A user-facing status change: a lost race is a 409, not a 500.

    ``cancel_run`` racing another writer mid-step is a normal correctness event,
    not an internal error; tell the client to refresh instead of leaking a
    traceback.
    """
    try:
        await _set_status(db, run, target, reason=reason)
    except RunClaimLost as exc:
        raise AppError(
            409,
            "AGENT_RUN_STATE_CHANGED",
            "This run changed state while your request was in flight. "
            "Refresh and check its current status.",
        ) from exc


async def pause_run(run: AgentRun, user: User, db: AsyncSession, *, reason: str) -> AgentRun:
    await _guarded_status(db, run, AgentRunStatus.PAUSED, reason=reason)
    await _append_event(db, run, AgentEventType.RUN_PAUSED, reason, metadata={"reason": reason})
    await _audit_run(
        db,
        run,
        user,
        AuditEventType.AGENT_RUN_PAUSED,
        entity_type="agent_run",
        metadata={"reason": reason},
    )
    await db.flush()
    return run


async def resume_run(
    run: AgentRun, user: User, db: AsyncSession, *, note: str | None = None
) -> AgentRun:
    """Resume a paused, waiting or blocked run.

    A blocked run additionally requires that its wall is actually resolved, which
    is why this cannot simply set the status: "I fixed it" has to be checked
    against the graph rather than taken on trust.
    """
    status = parse_status(run.status)
    if status == AgentRunStatus.BLOCKED:
        await _assert_block_resolved(run, db)

    await _guarded_status(db, run, AgentRunStatus.RUNNING)
    run.heartbeat_at = datetime.now(UTC)
    await _append_event(
        db,
        run,
        AgentEventType.RUN_RESUMED,
        "Agent run resumed.",
        metadata={"from_status": status.value, "note": note}
        if note
        else {"from_status": status.value},
    )
    await _audit_run(
        db,
        run,
        user,
        AuditEventType.AGENT_RUN_RESUMED,
        entity_type="agent_run",
        metadata={"from_status": status.value},
    )
    await db.flush()
    return run


async def _assert_block_resolved(run: AgentRun, db: AsyncSession) -> None:
    """Refuse to resume a blocked run whose cause is still present.

    Without this, "resume" would be a way to make the agent push through a wall
    it already reported it could not pass.
    """
    if run.plan_id is None:
        return
    plan = await db.get(AcademicWorkPlan, run.plan_id)
    if plan is None:
        raise AppError(409, "AGENT_PLAN_MISSING", "This run's plan no longer exists.")
    nodes = await _task_nodes(db, plan)
    if any(n.status == AcademicTaskStatus.BLOCKED.value for n in nodes):
        blocked = ", ".join(
            sorted(n.key for n in nodes if n.status == AcademicTaskStatus.BLOCKED.value)
        )
        raise AppError(
            409,
            "AGENT_STILL_BLOCKED",
            f"These tasks are still blocked: {blocked}.",
            {
                "blocked_tasks": [
                    n.key for n in nodes if n.status == AcademicTaskStatus.BLOCKED.value
                ]
            },
        )


async def cancel_run(
    run: AgentRun, user: User, db: AsyncSession, *, reason: str = "Cancelled by the student."
) -> AgentRun:
    """Cancel a run. Permitted from any non-terminal state, including waiting."""
    await _guarded_status(db, run, AgentRunStatus.CANCELLED, reason=reason)
    # A pending checkpoint belongs to a run that no longer exists; leaving it
    # pending would show the student a question that will never be answered.
    await _resolve_open_checkpoints(
        db,
        run,
        user,
        resolution="The run was cancelled.",
        status_value=AgentCheckpointStatus.CANCELLED,
    )
    await _append_event(db, run, AgentEventType.RUN_CANCELLED, reason, metadata={"reason": reason})
    await _audit_run(
        db,
        run,
        user,
        AuditEventType.AGENT_RUN_CANCELLED,
        entity_type="agent_run",
        metadata={"reason": reason},
    )
    await db.flush()
    return run


async def _resolve_open_checkpoints(
    db: AsyncSession,
    run: AgentRun,
    user: User,
    *,
    resolution: str,
    status_value: AgentCheckpointStatus = AgentCheckpointStatus.RESOLVED,
) -> list[AgentCheckpoint]:
    rows = list(
        await db.scalars(
            select(AgentCheckpoint).where(
                AgentCheckpoint.run_id == run.id,
                AgentCheckpoint.status == AgentCheckpointStatus.PENDING.value,
            )
        )
    )
    for row in rows:
        row.status = status_value.value
        row.response = resolution
        row.resolved_at = datetime.now(UTC)
        row.resolved_by_id = user.id
    if rows:
        await db.flush()
    return rows


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


async def _persist_artifact(
    db: AsyncSession,
    run: AgentRun,
    task: PlanTask | None,
    *,
    title: str,
    artifact_type: AgentArtifactType,
    content: str,
    metadata: Mapping[str, Any] | None = None,
    deliverable_key: str | None = None,
    worker_name: str | None = None,
    user: User | None = None,
    ownership: AgentArtifactOwnership = AgentArtifactOwnership.AGENT_OWNED,
) -> AgentArtifact:
    """Persist an artifact, superseding any previous revision.

    Revisions accumulate rather than overwrite, because "what the run produced"
    and "what the student asked for instead" are different things and a plan that
    silently drops the first is not reviewable.

    Ownership is enforced, not decorative. The runtime may only write
    ``AGENT_OWNED`` work: a request to persist ``USER_OWNED`` output through this
    path is a bug, because letting the agent label its own draft as the student's
    would defeat the guard that stops a tool overwriting student work.
    """
    if ownership is not AgentArtifactOwnership.AGENT_OWNED:
        raise AppError(
            500,
            "AGENT_ARTIFACT_OWNERSHIP_INVALID",
            "The runtime may only persist agent-owned artifacts.",
            {"ownership": ownership.value},
        )
    task_id = task.id if task else None
    revision = 1
    if task_id is not None:
        latest = await db.scalar(
            select(func.max(AgentArtifact.revision)).where(
                AgentArtifact.run_id == run.id, AgentArtifact.task_id == task_id
            )
        )
        revision = int(latest or 0) + 1
        previous = list(
            await db.scalars(
                select(AgentArtifact).where(
                    AgentArtifact.run_id == run.id,
                    AgentArtifact.task_id == task_id,
                    AgentArtifact.revision == revision - 1,
                )
            )
        )
        for old in previous:
            old.status = AgentArtifactStatus.SUPERSEDED.value

    artifact_metadata = dict(metadata or {})
    if "ui" not in artifact_metadata:
        ui = build_artifact_ui(title=title, artifact_type=artifact_type.value)
        if ui is not None:
            artifact_metadata["ui"] = ui
    artifact = AgentArtifact(
        run_id=run.id,
        task_id=task_id,
        title=title,
        artifact_type=artifact_type.value,
        status=AgentArtifactStatus.DRAFT.value,
        ownership=ownership.value,
        content=content,
        metadata_json=artifact_metadata,
        worker_name=worker_name,
        revision=revision,
        deliverable_key=deliverable_key,
        created_by_id=user.id if user else run.triggered_by_id,
    )
    db.add(artifact)
    await db.flush()
    await _append_event(
        db,
        run,
        AgentEventType.ARTIFACT_CREATED,
        f"Created {artifact_type.value.lower().replace('_', ' ')} “{title[:120]}”.",
        metadata={"artifact_id": str(artifact.id), "revision": revision},
        task_id=task_id,
    )
    return artifact


#: Cap on a stored string field in an invocation row. A tool result is a
#: user-safe summary, not the artifact; the full body lives on the artifact.
_INVOCATION_TEXT_LIMIT: Final = 500

#: Cap on one artifact body handed to ``read_artifact``. The runtime decides what a
#: tool may re-read; an unbounded body would let a run pull its whole history into
#: a single step. The student still has the full artifact; this is the tool's view.
_ARTIFACT_READ_LIMIT: Final = 8_000


def _bounded_invocation_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Trim an invocation payload to something that stays small in the log.

    Every value is kept JSON-serialisable: strings are truncated, lists are
    capped and their string items truncated, and anything else is stringified.
    The invocation log is observability, not storage — the artifact holds the
    full body — so a bounded snapshot is exactly the right size.
    """
    bounded: dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, str):
            bounded[key] = value[:_INVOCATION_TEXT_LIMIT]
        elif isinstance(value, bool | int | float) or value is None:
            bounded[key] = value
        elif isinstance(value, list):
            bounded[key] = [
                item[:_INVOCATION_TEXT_LIMIT] if isinstance(item, str) else item
                for item in value[:50]
            ]
        else:
            bounded[key] = str(value)[:_INVOCATION_TEXT_LIMIT]
    return bounded


def _record_tool_invocation(
    db: AsyncSession,
    *,
    run: AgentRun,
    task: PlanTask | None,
    task_key: str,
    worker_kind: str,
    tool_name: str,
    iteration: int,
    status: AgentToolInvocationStatus,
    args: Mapping[str, Any],
    result: ToolResult | None = None,
    error: str | None = None,
    duration_ms: int | None = None,
) -> AgentToolInvocation:
    """Record one tool call, whatever its outcome.

    Written for success, refusal and block alike. A blocked call is the most
    interesting row in the table — it is the evidence that the worker boundary
    did its job — so it is never silently dropped.
    """
    invocation = AgentToolInvocation(
        run_id=run.id,
        task_id=task.id if task else None,
        task_key=task_key,
        worker_kind=worker_kind,
        tool_name=tool_name,
        iteration=iteration,
        status=status.value,
        args=_bounded_invocation_payload(args),
        result=_bounded_invocation_payload(result.payload) if result is not None else None,
        error=error[:_INVOCATION_TEXT_LIMIT * 4] if error else None,
        duration_ms=duration_ms,
    )
    db.add(invocation)
    return invocation


# ---------------------------------------------------------------------------
# Checkpoints
# ---------------------------------------------------------------------------


async def _create_checkpoint(
    db: AsyncSession,
    run: AgentRun,
    *,
    question: str,
    checkpoint_type: AgentCheckpointType,
    task: PlanTask | None = None,
    context: str | None = None,
    options: Sequence[str] | None = None,
) -> AgentCheckpoint:
    """Persist a checkpoint and stop the run.

    The checkpoint is written in the same transaction as the status change, so a
    crash cannot produce a run that says "waiting for you" with no question, or a
    question with no run waiting on it.
    """
    limits = _limits_for(run)
    checkpoint = AgentCheckpoint(
        run_id=run.id,
        task_id=task.id if task else None,
        checkpoint_type=checkpoint_type.value,
        status=AgentCheckpointStatus.PENDING.value,
        question=question[:4_000],
        context=context[:4_000] if context else None,
        options=list(options) if options else None,
        ui=build_checkpoint_ui(
            question=question[:4_000],
            context=context[:4_000] if context else None,
            options=list(options) if options else None,
        ),
        expires_at=datetime.now(UTC) + timedelta(seconds=limits.checkpoint_ttl_seconds),
    )
    db.add(checkpoint)
    await db.flush()
    await _append_event(
        db,
        run,
        AgentEventType.CHECKPOINT_REQUESTED,
        f"Waiting for you: {question[:200]}",
        metadata={
            "checkpoint_id": str(checkpoint.id),
            "checkpoint_type": checkpoint_type.value,
            "options": list(options) if options else None,
        },
        task_id=checkpoint.task_id,
    )
    await _set_status(
        db,
        run,
        AgentRunStatus.WAITING_FOR_USER,
        reason=f"{checkpoint_type.value.lower()}: {question[:200]}",
    )
    return checkpoint


async def pending_checkpoint(run: AgentRun, db: AsyncSession) -> AgentCheckpoint | None:
    stmt = (
        select(AgentCheckpoint)
        .where(
            AgentCheckpoint.run_id == run.id,
            AgentCheckpoint.status == AgentCheckpointStatus.PENDING.value,
        )
        .order_by(AgentCheckpoint.requested_at.desc())
        .limit(1)
    )
    return cast("AgentCheckpoint | None", await db.scalar(stmt))


async def resolve_checkpoint(
    checkpoint: AgentCheckpoint,
    run: AgentRun,
    user: User,
    db: AsyncSession,
    *,
    response: str | None = None,
    selected_option: str | None = None,
    approved: bool | None = None,
    retry: bool = False,
) -> AgentCheckpoint:
    """Resolve a checkpoint from the student's answer.

    The selected option is validated against what was actually offered. A client
    that submits an option the checkpoint never offered is either stale or wrong,
    and accepting it would put an unvetted value into the next context.
    """
    if checkpoint.status != AgentCheckpointStatus.PENDING.value:
        raise AppError(
            409,
            "AGENT_CHECKPOINT_ALREADY_RESOLVED",
            "This question has already been answered.",
            {"status": checkpoint.status},
        )
    if checkpoint.options and selected_option and selected_option not in checkpoint.options:
        raise AppError(
            422,
            "AGENT_CHECKPOINT_OPTION_UNKNOWN",
            "That option was not offered for this question.",
            {"available": checkpoint.options},
        )
    if checkpoint.checkpoint_type in {
        AgentCheckpointType.CLARIFICATION.value,
        AgentCheckpointType.MISSING_INFORMATION.value,
    } and not (response or selected_option):
        raise AppError(
            422,
            "AGENT_CHECKPOINT_ANSWER_REQUIRED",
            "This question needs an answer before the run can continue.",
        )
    if (
        checkpoint.checkpoint_type
        in {
            AgentCheckpointType.APPROVAL.value,
            AgentCheckpointType.REVIEW.value,
            AgentCheckpointType.PERMISSION.value,
        }
        and approved is None
        and not (
            # A REVIEW checkpoint's options *are* the decision ("keep revising",
            # "move on", "stop"): choosing one of the offered options is a
            # complete decision on its own, and the resume path acts on it.
            # APPROVAL and PERMISSION are pure yes/no and still need the
            # explicit approve/reject.
            checkpoint.checkpoint_type == AgentCheckpointType.REVIEW.value
            and bool(selected_option)
        )
    ):
        raise AppError(
            422,
            "AGENT_CHECKPOINT_DECISION_REQUIRED",
            "Approve or reject so the run knows what to do next.",
        )

    checkpoint.status = AgentCheckpointStatus.RESOLVED.value
    # A permission retry is not a rejection: "try that step again" means ask the
    # runtime to look for another route, so the gate must produce a fresh
    # question instead of reading the old answer as refused.
    if approved is False and retry:
        checkpoint.response = "retry"
    else:
        checkpoint.response = response or selected_option or (
            "approved" if approved else "rejected"
        )
    checkpoint.resolved_at = datetime.now(UTC)
    checkpoint.resolved_by_id = user.id
    await db.flush()

    await _append_event(
        db,
        run,
        AgentEventType.CHECKPOINT_RESOLVED,
        "You answered the agent's question.",
        metadata={
            "checkpoint_id": str(checkpoint.id),
            "approved": approved,
            "retry": retry,
            "selected_option": selected_option,
        },
        task_id=checkpoint.task_id,
    )
    await _audit_run(
        db,
        run,
        user,
        AuditEventType.AGENT_CHECKPOINT_RESOLVED,
        entity_type="agent_checkpoint",
        entity_id=checkpoint.id,
        metadata={
            "approved": approved,
            "retry": retry,
            "selected_option": selected_option,
        },
    )

    # A REVIEW checkpoint offers real choices, so the resume path has to act on
    # the one chosen instead of always taking the same branch. "Stop" is terminal
    # (not a resumed run the student then has to stop again) and "move on" is the
    # only way to leave a draft behind without pretending another revision will
    # finish it. "Keep revising" needs no branch here: the resolved checkpoint
    # raises the revision allowance consulted below.
    choice = (selected_option or "").strip().lower()
    if (
        checkpoint.checkpoint_type == AgentCheckpointType.REVIEW.value
        and choice == "stop this run"
    ):
        await cancel_run(run, user, db, reason="You chose to stop this run.")
        await db.flush()
        return checkpoint
    if (
        checkpoint.checkpoint_type == AgentCheckpointType.REVIEW.value
        and choice.startswith("move on")
        and checkpoint.task_id is not None
    ):
        task = await db.get(PlanTask, checkpoint.task_id)
        if task is not None and task.status != AcademicTaskStatus.COMPLETED.value:
            task.status = AcademicTaskStatus.COMPLETED.value
            await _append_event(
                db,
                run,
                AgentEventType.TASK_COMPLETED,
                f"Completed {task.key} with the student's draft left as-is.",
                metadata={"task_key": task.key, "student_choice": selected_option},
                task_id=task.id,
            )
            await _audit_run(
                db,
                run,
                user,
                AuditEventType.AGENT_TASK_COMPLETED,
                entity_type="plan_task",
                entity_id=task.id,
                metadata={"task_key": task.key, "student_choice": selected_option},
            )

    # Answering the question is what unblocks the run. Without this the run stays
    # WAITING_FOR_USER forever: the question is resolved, but nothing is left
    # telling the runtime it may proceed, so the student's answer does nothing.
    if parse_status(run.status) is AgentRunStatus.WAITING_FOR_USER:
        await _set_status(db, run, AgentRunStatus.RUNNING, reason=None)
        await _append_event(
            db,
            run,
            AgentEventType.RUN_RESUMED,
            "You answered the question, so the run is continuing.",
            metadata={
                "checkpoint_id": str(checkpoint.id),
                "retry": retry,
                "selected_option": selected_option,
            },
        )
        await _audit_run(
            db,
            run,
            user,
            AuditEventType.AGENT_RUN_RESUMED,
            entity_type="agent_run",
            metadata={"after_checkpoint": str(checkpoint.id)},
        )
    await db.flush()
    return checkpoint


# ---------------------------------------------------------------------------
# Model routing
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Routing:
    model: str
    tier: str
    reason: str
    provider: LLMProvider | None


async def _route(
    db: AsyncSession,
    run: AgentRun,
    *,
    complexity_hint: str = "",
) -> _Routing:
    """Choose a model for this run and return a provider bound to it.

    The decision goes through the Phase 4 ``ModelRouter`` rather than picking a
    model here, so an agent run obeys exactly the same routing rules as analysis
    and planning. The one difference is that agent steps are run-scoped: a run
    that starts on the efficient tier stays there unless the router says
    otherwise, because switching mid-run would make the cost history unreadable.
    """
    from app.ai import build_llm_provider
    from app.ai.registry import ModelRegistry, ModelRouter

    complexity = ComplexityScore(level=_complexity_for(run), score=1.0, factors=[complexity_hint])
    registry = ModelRegistry(settings)
    selection = ModelRouter(registry).select(complexity)

    run.model = selection.model
    run.model_tier = selection.tier.value
    run.routing_reason = selection.reason[:300]

    provider: LLMProvider | None = None
    try:
        provider = build_llm_provider(settings, model=selection.model)
    except LLMUnavailableError:
        # A provider that cannot be built is not a routing failure. The run keeps
        # its routing decision and the step fails with a category the retry
        # policy understands, which is more informative than refusing to start.
        logger.warning("agent_provider_unavailable", extra={"model": selection.model})

    await _append_event(
        db,
        run,
        AgentEventType.MODEL_SELECTED,
        f"Using the {selection.tier.value.lower()} model for this step.",
        metadata={
            "model": selection.model,
            "tier": selection.tier.value,
            "reason": selection.reason,
            "confidence": selection.confidence,
        },
    )
    return _Routing(
        model=selection.model,
        tier=selection.tier.value,
        reason=selection.reason,
        provider=provider,
    )


def _complexity_for(run: AgentRun) -> ComplexityLevel:
    """Agent steps are treated as medium complexity by default.

    Deliberately conservative and uniform. Per-step complexity would need the
    task graph and the remaining budget, and getting it subtly wrong means either
    paying for the advanced tier on trivial steps or dropping requirements on hard
    ones. Phase 5 prefers the boring middle, and the ``complexity_hint`` is
    recorded as a routing factor so the decision stays auditable.
    """
    return ComplexityLevel.MEDIUM


# ---------------------------------------------------------------------------
# The execution loop
# ---------------------------------------------------------------------------


async def execute_run(
    run: AgentRun,
    user: User,
    db: AsyncSession,
    *,
    provider: LLMProvider | None = None,
    tools: ToolRegistry | None = None,
    executors: ExecutorRegistry | None = None,
    workers: WorkerRegistry | None = None,
    predictors: PredictorRegistry | None = None,
    max_steps: int | None = None,
) -> StepOutcome:
    """Drive a run until it stops.

    Each iteration claims a version, commits the claim, and only then calls the
    provider. That ordering matters: the previous implementation took a row lock
    before the loop and held it until the run ended, so every step's provider
    call happened inside an open transaction holding a lock on the run row. A
    slow step therefore pinned a database connection for its whole duration, and
    the guarantee it bought - one writer - is available without a held lock
    because the claim is a compare-and-swap.

    A crash mid-run therefore leaves a consistent database and a recoverable
    state. A background worker would be the natural next step, but doing it inline
    keeps the ordering guarantee simple: a step's persistence completes before
    the next one starts.

    ``max_steps`` bounds this call without touching the run's own budget, which is
    what lets a test drive a partial run and a later call continue it.
    """
    tool_registry = tools or DEFAULT_TOOLS
    executor_registry = executors or ExecutorRegistry()
    worker_registry = workers or DEFAULT_WORKER_REGISTRY
    predictor_registry = predictors or PredictorRegistry()

    status = parse_status(run.status)
    if status in TERMINAL_STATUSES:
        raise AppError(409, "AGENT_RUN_FINISHED", "This run has already finished.")
    if status == AgentRunStatus.CREATED:
        await _set_status(db, run, AgentRunStatus.STARTING)
        run.started_at = run.started_at or datetime.now(UTC)
    elif status in AWAITING_PERSON or status == AgentRunStatus.BLOCKED:
        raise AppError(
            409,
            "AGENT_RUN_NOT_RUNNABLE",
            "This run is waiting on you and cannot advance until you respond.",
            {"status": run.status, "paused_reason": run.paused_reason},
        )

    # Whatever the caller did before handing the run over (e.g. start_run) is
    # committed here, so the claim below is the only thing this function's own
    # transactions have to serialise against.
    await db.commit()
    # Re-entering a run that is already going is normal — a resumed step, or a
    # checkpoint answered moments ago. The state machine has no RUNNING -> RUNNING
    # edge on purpose, so treat that as the no-op it is instead of a contradiction.
    if status is not AgentRunStatus.RUNNING:
        await _set_status(db, run, AgentRunStatus.RUNNING)

    if run.plan_id is None:
        return await _fail_run(
            db,
            run,
            user,
            code="AGENT_PLAN_MISSING",
            message="This run's plan no longer exists.",
            category=AgentFailureCategory.SYSTEM_ERROR,
        )

    plan = await db.get(AcademicWorkPlan, run.plan_id)
    if plan is None:
        return await _fail_run(
            db,
            run,
            user,
            code="AGENT_PLAN_MISSING",
            message="This run's plan no longer exists.",
            category=AgentFailureCategory.SYSTEM_ERROR,
        )
    assignment = await _assignment_for_plan(plan, db)

    # ML intelligence: record a feature snapshot and an estimate for each task
    # before execution starts. Idempotent per run, and every failure path is
    # swallowed inside ``record_run_predictions``: an estimate is an enhancement
    # and must never be able to stop the student's run.
    from app.modules.intelligence import default_orchestrator
    from app.modules.intelligence.orchestrator import record_run_predictions

    await record_run_predictions(db, run, plan, default_orchestrator())

    limits = _limits_for(run)
    steps = max_steps if max_steps is not None else limits.max_iterations
    routing: _Routing | None = None
    if provider is not None:
        routing = _Routing(
            model="injected", tier="EFFICIENT", reason="Injected provider", provider=provider
        )

    for _ in range(steps):
        if parse_status(run.status) in TERMINAL_STATUSES | AWAITING_PERSON:
            break
        try:
            assert_iteration_budget(limits, run.iteration_count)
        except BudgetExceeded as exc:
            return await _fail_run(
                db,
                run,
                user,
                code=exc.code,
                message=exc.message,
                category=exc.category,
            )

        run_id = run.id
        try:
            await claim_step(run, db)
        except RunClaimLost as lost:
            # Another writer is mid-step. Stopping is correct: continuing would
            # mean two executors working the same plan, which is precisely what
            # the single-writer rule exists to prevent.
            logger.info(
                "agent_step_claim_lost",
                extra={"run_id": str(run_id), "detail": str(lost)},
            )
            await db.rollback()
            # Re-read rather than trusting the stale in-memory status: the whole
            # point of the race is that another writer has since changed it, and
            # reporting our own copy would be a lie.
            current = await db.scalar(
                select(AgentRun.status).where(AgentRun.id == run_id)
            )
            return StepOutcome(
                kind="BUSY",
                run_status=parse_status(current or AgentRunStatus.RUNNING.value),
                detail="Another worker is already advancing this run.",
            )

        nodes = await _task_nodes(db, plan)
        selection = select_next_task(nodes)
        if selection.task is None:
            return await _finish_run(
                db, run, user, selection, nodes, complete=not _has_unfinished(nodes)
            )

        advisory = advise(
            predictor_registry.features(nodes),
            selection=selection,
            executable=frozenset(selection.runnable_keys),
        )
        if advisory.suggestion is not None:
            # Recorded whether it was applied or discarded. A predictor that is
            # routinely overruled is a fact worth seeing, and one that is
            # routinely followed is a fact worth auditing.
            logger.info(
                "agent_prediction",
                extra={
                    "run_id": str(run.id),
                    "suggestion": advisory.suggestion,
                    "applied": advisory.applied,
                },
            )
        node = selection.task
        task = await _task_by_key(db, plan.id, node.key)

        if routing is None:
            routing = await _route(db, run, complexity_hint=node.type)
        active_provider = routing.provider or provider

        outcome = await _run_step(
            db,
            run,
            user,
            plan,
            assignment,
            task,
            node,
            nodes,
            active_provider,
            tool_registry,
            executor_registry,
            worker_registry,
            limits,
        )
        # Commit after every step, not only on terminal outcomes. An ADVANCED
        # step has already been paid for (provider call charged, artifacts and
        # invocations flushed); leaving its rows to ride uncommitted in the
        # session until the *next* claim's commit means a lost claim or a crash
        # in between rolls back evidence of work the run was billed for. The
        # claim itself was committed before the step began, so this commit is
        # not re-opening the CAS.
        await db.commit()
        if outcome.kind != "ADVANCED":
            return outcome

    # Out of steps with work still to do. The loop knows it stopped, so it must
    # say so rather than leaving the run claiming to be RUNNING with no worker
    # behind it -- that state is indistinguishable from a crashed one until the
    # heartbeat expires, and a student watching it would wait for nothing.
    if parse_status(run.status) is AgentRunStatus.RUNNING:
        await _pause_run_internal(
            run,
            user,
            db,
            reason=(
                f"Paused after using the whole step budget ({run.max_iterations}). "
                "Resume to continue."
            ),
        )
    await db.commit()
    return StepOutcome(
        kind="STEP_LIMIT",
        run_status=parse_status(run.status),
        detail="Stopped after using the whole step budget.",
    )


async def _task_by_key(db: AsyncSession, plan_id: UUID, key: str) -> PlanTask | None:
    stmt = select(PlanTask).where(PlanTask.plan_id == plan_id, PlanTask.key == key)
    return cast("PlanTask | None", await db.scalar(stmt))


def _has_unfinished(nodes: Sequence[TaskNode]) -> bool:
    return any(
        n.status not in {AcademicTaskStatus.COMPLETED.value, AcademicTaskStatus.SKIPPED.value}
        for n in nodes
    )


async def _run_step(
    db: AsyncSession,
    run: AgentRun,
    user: User,
    plan: AcademicWorkPlan,
    assignment: Assignment,
    task: PlanTask | None,
    node: TaskNode,
    nodes: Sequence[TaskNode],
    provider: LLMProvider | None,
    tools: ToolRegistry,
    executors: ExecutorRegistry,
    workers: WorkerRegistry,
    limits: AgentLimits,
) -> StepOutcome:
    """One iteration: select, build context, decide, act, record."""
    worker = workers.worker_for_task(node.type)
    #: Which bounded capability set this task runs under. Recorded before any model
    #: call so "why could this step not use tool X" is answerable from the stream.
    await _append_event(
        db,
        run,
        AgentEventType.WORKER_SELECTED,
        f"Worker {worker.kind.value} will serve {node.key}.",
        metadata={
            "task_key": node.key,
            "worker": worker.kind.value,
            "tool_count": len(worker.tool_ids),
        },
        task_id=task.id if task else None,
    )
    await _append_event(
        db,
        run,
        AgentEventType.TASK_SELECTED,
        f"Selected task {node.key}.",
        metadata={
            "task_key": node.key,
            "title": task.title if task else None,
            "priority": node.priority,
            "type": node.type,
        },
    )

    context = await _build_context(db, run, user, plan, assignment, task, node)
    await _append_event(
        db,
        run,
        AgentEventType.CONTEXT_BUILT,
        f"Assembled {context.total_chars} characters of context.",
        metadata={
            "chars": context.total_chars,
            "truncated": context.truncated,
            "digest": context.digest(),
            # Which sources fed this step and how much of each survived. Stored
            # on the event so "why did the agent do that" is answerable after the
            # fact without re-running the step.
            "task_key": node.key,
            "provenance": list(context.provenance),
        },
    )

    attempt = await _attempt_number(db, run, task)
    executor_kind = executors.executor_for_task(node.type)
    execution = AgentTaskExecution(
        run_id=run.id,
        task_id=task.id if task else uuid4(),
        task_key=node.key,
        attempt=attempt,
        status=AgentExecutionStatus.FAILED.value,
        executor=executor_kind.value,
        worker=worker.kind.value,
        started_at=datetime.now(UTC),
    )
    db.add(execution)
    await db.flush()

    if task is not None and task.status == AcademicTaskStatus.PENDING.value:
        task.status = AcademicTaskStatus.IN_PROGRESS.value

    await _append_event(
        db,
        run,
        AgentEventType.TASK_STARTED,
        f"Working on {node.key} (attempt {attempt}).",
        metadata={
            "task_key": node.key,
            "attempt": attempt,
            "executor": executor_kind.value,
            "worker": worker.kind.value,
        },
        task_id=task.id if task else None,
        execution_id=execution.id,
    )

    # ---- decide / dispatch, with a bounded tool-call loop ------------
    # A single step may spend a few of its decisions on tool calls. Every call
    # costs a provider round-trip and, on success, is either terminal (artifact
    # persisted, checkpoint opened) or feeds its result back for one more
    # decision. The budget is :attr:`~AgentLimits.max_tool_calls_per_step`, so a
    # model that reads context repeatedly instead of deciding is stopped rather
    # than billed until the step times out.
    tool_results: list[str] = []
    tool_calls = 0
    #: Tool dispatches already recorded for this run, so the run-scoped ceiling
    #: is enforced across steps and cannot be reset by a resume.
    run_tool_calls = int(
        await db.scalar(
            select(func.count())
            .select_from(AgentToolInvocation)
            .where(AgentToolInvocation.run_id == run.id)
        )
        or 0
    )
    #: Same tool and same arguments answered from here for the rest of this step.
    #: Every tool in the registry is deterministic, so a repeat cannot learn
    #: anything new: serving it from cache spends no provider round-trip and
    #: cannot be used to loop.
    step_cache: dict[str, ToolResult] = {}
    while True:
        decision_raw: str
        if provider is None:
            decision_raw = json.dumps(
                {
                    "action": AgentAction.MARK_BLOCKED.value,
                    "task_key": node.key,
                    "reason": "No model provider is configured for this deployment.",
                    "confidence": 1.0,
                    "blocked_reason": "No provider is available.",
                }
            )
        else:
            try:
                request = build_decision_request(
                    context,
                    registry=tools,
                    tool_ids=frozenset(worker.tool_ids),
                    max_output_tokens=_decision_output_tokens(limits),
                    tool_output=tool_results[-1] if tool_results else None,
                )
                _gate_provider_call(run, limits, provider, request)
                started_at = datetime.now(UTC)
                await _append_event(
                    db,
                    run,
                    AgentEventType.LLM_REQUEST_STARTED,
                    f"Asked the model for the next step on {node.key}.",
                    metadata={"model": run.model, "tier": run.model_tier},
                    task_id=task.id if task else None,
                    execution_id=execution.id,
                )
                response = await asyncio.wait_for(
                    provider.complete(request),
                    timeout=limits.step_timeout_seconds,
                )
                latency_ms = int((datetime.now(UTC) - started_at).total_seconds() * 1000)
                decision_raw = response.content
                execution.model = response.model
                execution.token_usage = response.usage.as_dict()
                _charge_run(run, response)
                usage = response.usage.as_dict()
                await _append_event(
                    db,
                    run,
                    AgentEventType.LLM_REQUEST_COMPLETED,
                    "The model answered the step request.",
                    metadata={
                        "model": response.model,
                        "iteration": run.iteration_count,
                        "token_usage": usage,
                        "estimated_cost": (
                            str(response.estimated_cost)
                            if getattr(response, "estimated_cost", None) is not None
                            else None
                        ),
                    },
                    task_id=task.id if task else None,
                    execution_id=execution.id,
                    outcome="SUCCESS",
                    duration_ms=latency_ms,
                )
            except TimeoutError:
                return await _record_step_failure(
                    db,
                    run,
                    user,
                    execution,
                    task,
                    node,
                    code="AGENT_STEP_TIMEOUT",
                    message="The model did not respond in time.",
                    category=AgentFailureCategory.TRANSIENT_PROVIDER,
                )
            except (LLMUnavailableError, LLMError) as exc:
                await _append_event(
                    db,
                    run,
                    AgentEventType.LLM_REQUEST_FAILED,
                    "The model did not answer this step.",
                    metadata={
                        "model": run.model,
                        "error_code": getattr(exc, "code", "AGENT_PROVIDER_ERROR"),
                        "error_message": str(getattr(exc, "message", str(exc)))[:200],
                    },
                    task_id=task.id if task else None,
                    execution_id=execution.id,
                    outcome="FAILED",
                    severity="ERROR",
                )
                return await _record_step_failure(
                    db,
                    run,
                    user,
                    execution,
                    task,
                    node,
                    code=getattr(exc, "code", "AGENT_PROVIDER_ERROR"),
                    message=getattr(exc, "message", str(exc)),
                    category=(
                        AgentFailureCategory.TRANSIENT_PROVIDER
                        if not isinstance(exc, LLMTimeoutError)
                        else AgentFailureCategory.TRANSIENT_PROVIDER
                    ),
                )
            except BudgetExceeded as exc:
                return await _fail_run(
                    db, run, user, code=exc.code, message=exc.message, category=exc.category
                )

        # ---- validate -------------------------------------------------
        approval_keys = approval_required_keys(nodes)
        decision_ctx = DecisionContext(
            run_id=run.id,
            mode=AgentRunMode(run.mode),
            executable_task_keys=frozenset(select_next_task(nodes).runnable_keys),
            tasks={
                n.key: TaskView(
                    key=n.key,
                    status=n.status,
                    position=n.position,
                    depends_on=n.depends_on,
                    acceptance_criteria=(),
                )
                for n in nodes
            },
            artifact_ids=frozenset(
                str(row)
                for row in await db.scalars(
                    select(AgentArtifact.id).where(AgentArtifact.run_id == run.id)
                )
            ),
            approval_required_keys=approval_keys,
            available_tools=frozenset(worker.tool_ids),
            tool_permissions={
                name: tools.get(name).permissions for name in worker.tool_ids
            },
            granted_permissions=DEFAULT_GRANTED_PERMISSIONS,
        )
        try:
            decision = parse_decision(decision_raw)
        except DecisionRejected as rejection:
            return await _record_step_failure(
                db,
                run,
                user,
                execution,
                task,
                node,
                code=rejection.code,
                message=rejection.message,
                category=AgentFailureCategory.VALIDATION_ERROR,
                validation_errors=rejection.errors,
                detail=f"rejected at the {rejection.layer} layer",
            )
        try:
            validate_semantics(decision, decision_ctx)
            validate_permissions(decision, decision_ctx)
        except DecisionRejected as rejection:
            # A CALL_TOOL the runtime refused is the most interesting row in the
            # invocation log: it is the evidence that the worker boundary held.
            # Record it before the step fails, so "the model kept reaching for a
            # tool this worker does not have" is countable from the log alone.
            if decision.action == AgentAction.CALL_TOOL and decision.tool:
                _record_tool_invocation(
                    db,
                    run=run,
                    task=task,
                    task_key=node.key,
                    worker_kind=worker.kind.value,
                    tool_name=decision.tool,
                    iteration=run.iteration_count,
                    status=AgentToolInvocationStatus.BLOCKED,
                    args=dict(decision.tool_arguments or {}),
                    error=rejection.message,
                )
            return await _record_step_failure(
                db,
                run,
                user,
                execution,
                task,
                node,
                code=rejection.code,
                message=rejection.message,
                category=AgentFailureCategory.VALIDATION_ERROR,
                validation_errors=rejection.errors,
                detail=f"rejected at the {rejection.layer} layer",
            )

        decision_row = AgentDecision(
            run_id=run.id,
            iteration=run.iteration_count,
            # Within one iteration: the slot counts the tool calls already made,
            # so a step that reads context twice records three rows (two calls
            # and the final decision) rather than colliding on one slot.
            slot=tool_calls,
            action=decision.action.value,
            reason=decision.reason,
            expected_output=decision.expected_output,
            confidence=decision.confidence,
            model=execution.model,
            model_tier=run.model_tier,
            payload={
                "task_key": decision.task_key,
                "artifact_type": decision.artifact_type.value if decision.artifact_type else None,
                "artifact_id": decision.artifact_id,
                "question": decision.question,
                "blocked_reason": decision.blocked_reason,
                "tool": decision.tool,
                "layer": "validated",
            },
        )
        db.add(decision_row)
        await db.flush()
        await _append_event(
            db,
            run,
            AgentEventType.DECISION_RECORDED,
            f"Decided to {decision.action.value.lower().replace('_', ' ')}.",
            metadata={"action": decision.action.value, "confidence": decision.confidence},
            task_id=task.id if task else None,
            execution_id=execution.id,
        )

        if decision.action != AgentAction.CALL_TOOL:
            return await _apply_decision(
                db,
                run,
                user,
                plan,
                task,
                node,
                execution,
                decision,
                decision_row,
                context,
                provider,
                tools,
                executors,
                worker.kind.value,
                limits,
            )

        # ---- CALL_TOOL dispatch --------------------------------------
        # Reached only through ``invoke_tool``: that one function is the only
        # path from a decision to a tool, and it enforces the granted
        # permission set before calling the tool's ``invoke``.
        # Run-scoped ceiling first: a model can stay inside the per-step budget
        # every step and still spend a hundred calls over a run. Enforced from
        # persisted rows so a resume cannot hand it a fresh allowance.
        try:
            assert_tool_run_budget(limits, run_tool_calls)
        except BudgetExceeded as exc:
            return await _fail_run(
                db, run, user, code=exc.code, message=exc.message, category=exc.category
            )
        run_tool_calls += 1

        if tool_calls >= limits.max_tool_calls_per_step:
            return await _record_step_failure(
                db,
                run,
                user,
                execution,
                task,
                node,
                code="AGENT_TOOL_CALL_LIMIT",
                message=(
                    f"This step allows at most {limits.max_tool_calls_per_step} tool calls; "
                    "the model kept calling tools instead of deciding."
                ),
                category=AgentFailureCategory.VALIDATION_ERROR,
                detail="tool budget exhausted in one step",
            )
        tool_calls += 1

        # A repeated call in the same step is answered from cache. Every tool in
        # the registry is deterministic, so re-running identical arguments cannot
        # produce new information and only risks a loop that bills the student
        # twice for the same answer. The decision itself was still a paid
        # round-trip, which is why the counters above still moved.
        started = time.perf_counter()
        cache_key = _tool_cache_key(decision.tool, decision.tool_arguments or {})
        cached = cache_key in step_cache

        # ---- Approval gate ---------------------------------------------
        # A grant means "this tool may run in general"; an approval means
        # "this invocation runs now". HIGH-risk tools (sandbox execution,
        # external delegation) need the second, from a person, bound to the
        # exact (tool, arguments): see policy.ApprovalPolicy. The gate is
        # satisfied by a RESOLVED PERMISSION checkpoint with this binding, so
        # a resume after approval replays the step and proceeds, while a
        # rejection blocks the call every time the model retries it.
        if decision.tool is not None and settings.agent_tool_approval_required:
            registration = _tool_registration(decision.tool, tools)
            if registration is not None:
                decision_ = DEFAULT_POLICY.evaluate_tool(
                    tool_name=decision.tool,
                    risk_level=registration.risk_level.value,
                    permissions=registration.permissions,
                    args=dict(decision.tool_arguments or {}),
                )
                if decision_.requires_approval and not cached:
                    resolution = await _tool_approval_state(
                        db, run.id, decision_.binding or ""
                    )
                    if resolution == "pending":
                        await _close_execution(
                            db, execution, AgentExecutionStatus.NEEDS_APPROVAL, decision_.reason
                        )
                        decision_row.outcome = "AWAITING_APPROVAL"
                        checkpoint = await _create_checkpoint(
                            db,
                            run,
                            question=decision_.reason,
                            checkpoint_type=AgentCheckpointType.PERMISSION,
                            task=task,
                            context=decision_.binding,
                            options=["approve", "reject"],
                        )
                        await db.flush()
                        return StepOutcome(
                            kind="WAITING",
                            run_status=AgentRunStatus.WAITING_FOR_USER,
                            detail=decision_.reason,
                            checkpoint_id=checkpoint.id,
                            decision_action=decision.action,
                            task_key=node.key,
                        )
                    if resolution == "rejected":
                        _record_tool_invocation(
                            db,
                            run=run,
                            task=task,
                            task_key=node.key,
                            worker_kind=worker.kind.value,
                            tool_name=decision.tool,
                            iteration=run.iteration_count,
                            status=AgentToolInvocationStatus.BLOCKED,
                            args=dict(decision.tool_arguments or {}),
                            error="You rejected this operation.",
                        )
                        await _append_event(
                            db,
                            run,
                            AgentEventType.TOOL_BLOCKED,
                            f"Blocked {decision.tool!r}: you rejected this operation.",
                            metadata={"tool": decision.tool, "code": "TOOL_PERMISSION_DENIED"},
                            task_id=task.id if task else None,
                            execution_id=execution.id,
                        )
                        decision_row.outcome = "TOOL_BLOCKED"
                        return await _record_step_failure(
                            db,
                            run,
                            user,
                            execution,
                            task,
                            node,
                            code="TOOL_PERMISSION_DENIED",
                            message="You rejected this operation, so it cannot run.",
                            category=AgentFailureCategory.PERMISSION_DENIED,
                            detail="tool rejected at approval gate",
                        )

        # The sandbox gateway is bound to *this* run and assignment. A tool that
        # submits code cannot name a different workspace, backend or limit: those
        # are fixed here, in the runtime, where the request is not the model's.
        execution_gateway = (
            ExecutionGateway(
                db=db,
                settings=settings,
                storage=get_storage(),
                workspace_id=assignment.workspace_id,
                requested_by_id=user.id,
                assignment_id=assignment.id,
                agent_run_id=run.id,
                task_id=task.id if task else None,
            )
            if settings.execution_enabled
            else None
        )
        tool_ctx = ToolContext(
            run_id=run.id,
            task_id=task.id if task else None,
            task_key=node.key,
            context=context.text,
            context_sections=context.sections,
            execution=execution_gateway,
            external_agent=build_external_agent(settings),
            prior_artifacts=tuple(
                await db.scalars(
                    select(AgentArtifact.title)
                    .where(AgentArtifact.run_id == run.id)
                    .order_by(AgentArtifact.created_at)
                )
            ),
            artifact_texts={
                title: content[:_ARTIFACT_READ_LIMIT]
                for title, content in (
                    await db.execute(
                        select(AgentArtifact.title, AgentArtifact.content)
                        .where(AgentArtifact.run_id == run.id)
                        .order_by(AgentArtifact.created_at)
                    )
                ).all()
            },
        )
        await _append_event(
            db,
            run,
            AgentEventType.TOOL_SELECTED,
            f"Selected tool {decision.tool}.",
            metadata={
                "tool": decision.tool,
                "purpose": decision.tool_purpose,
                "cached": cached,
            },
            task_id=task.id if task else None,
            execution_id=execution.id,
        )
        await _append_event(
            db,
            run,
            AgentEventType.TOOL_INVOCATION_STARTED,
            f"Starting tool {decision.tool}.",
            metadata={"tool": decision.tool},
            task_id=task.id if task else None,
            execution_id=execution.id,
        )
        try:
            assert decision.tool is not None
            result = step_cache.get(cache_key)
            if result is None:
                result = await invoke_tool(
                    decision.tool,
                    dict(decision.tool_arguments or {}),
                    tool_ctx,
                    registry=tools,
                    granted=DEFAULT_GRANTED_PERMISSIONS,
                )
        except (ToolNotRegisteredError, ToolPermissionError) as exc:
            _record_tool_invocation(
                db,
                run=run,
                task=task,
                task_key=node.key,
                worker_kind=worker.kind.value,
                tool_name=decision.tool or "?",
                iteration=run.iteration_count,
                status=AgentToolInvocationStatus.BLOCKED,
                args=dict(decision.tool_arguments or {}),
                error=exc.message,
            )
            await _append_event(
                db,
                run,
                AgentEventType.TOOL_BLOCKED,
                f"Blocked tool {decision.tool!r}: {exc.message[:200]}",
                metadata={"tool": decision.tool, "code": exc.code},
                task_id=task.id if task else None,
                execution_id=execution.id,
            )
            decision_row.outcome = "TOOL_BLOCKED"
            return await _record_step_failure(
                db,
                run,
                user,
                execution,
                task,
                node,
                code=exc.code,
                message=exc.message,
                category=(
                    AgentFailureCategory.VALIDATION_ERROR
                    if isinstance(exc, ToolNotRegisteredError)
                    else AgentFailureCategory.PERMISSION_DENIED
                ),
                detail="tool blocked at dispatch",
            )
        if result.structured_status.is_ok:
            step_cache[cache_key] = result
        if not result.structured_status.is_ok or decision.tool is None:
            invocation_status = _INVOCATION_STATUS_BY_TOOL_STATUS[result.structured_status]
            _record_tool_invocation(
                db,
                run=run,
                task=task,
                task_key=node.key,
                worker_kind=worker.kind.value,
                tool_name=decision.tool or "?",
                iteration=run.iteration_count,
                status=invocation_status,
                args=dict(decision.tool_arguments or {}),
                result=result,
                error=result.reason or result.summary,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            await _append_event(
                db,
                run,
                AgentEventType.TOOL_INVOCATION_FAILED,
                f"Tool {decision.tool or '?'} ended {result.structured_status.value}: "
                f"{(result.reason or '')[:200]}",
                metadata={
                    "tool": decision.tool,
                    "status": result.structured_status.value,
                    "reason": result.reason,
                },
                task_id=task.id if task else None,
                execution_id=execution.id,
            )
            if result.structured_status is AgentToolStatus.BLOCKED:
                await _append_event(
                    db,
                    run,
                    AgentEventType.TOOL_BLOCKED,
                    f"Tool {decision.tool or '?'!r} refused: {(result.reason or '')[:200]}",
                    metadata={"tool": decision.tool, "reason": result.reason},
                    task_id=task.id if task else None,
                    execution_id=execution.id,
                )
                decision_row.outcome = "TOOL_BLOCKED"
            else:
                decision_row.outcome = result.structured_status.value
            return await _record_step_failure(
                db,
                run,
                user,
                execution,
                task,
                node,
                code="AGENT_TOOL_REFUSED",
                message=result.reason or result.summary,
                category=_FAILURE_CATEGORY_BY_TOOL_STATUS[result.structured_status],
                detail=f"tool returned {result.structured_status.value}",
            )

        _record_tool_invocation(
            db,
            run=run,
            task=task,
            task_key=node.key,
            worker_kind=worker.kind.value,
            tool_name=decision.tool,
            iteration=run.iteration_count,
            status=AgentToolInvocationStatus.SUCCESS,
            args=dict(decision.tool_arguments or {}),
            result=result,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        decision_row.outcome = "TOOL_INVOKED"
        await _append_event(
            db,
            run,
            AgentEventType.TOOL_INVOCATION_COMPLETED,
            f"Tool {decision.tool} ended {result.structured_status.value}.",
            metadata={
                "tool": decision.tool,
                "status": result.structured_status.value,
                "cached": cached,
                "warnings": list(result.warnings),
            },
            task_id=task.id if task else None,
            execution_id=execution.id,
        )
        await _append_event(
            db,
            run,
            AgentEventType.TOOL_INVOKED,
            f"Tool {decision.tool} {result.summary[:200]}",
            metadata={
                "tool": decision.tool,
                "cached": cached,
                "status": result.structured_status.value,
                "warnings": list(result.warnings),
            },
            task_id=task.id if task else None,
            execution_id=execution.id,
        )

        # Terminal dispatches: an artifact draft or a checkpoint end the step.
        if decision.tool == "write_artifact":
            existing = await _artifact_revisions(db, run, task)
            if existing >= await _revision_limit(db, run, task):
                await _close_execution(db, execution, AgentExecutionStatus.SUCCESS, result.summary)
                decision_row.outcome = "REVISION_LIMIT_REACHED"
                await _create_checkpoint(
                    db,
                    run,
                    checkpoint_type=AgentCheckpointType.REVIEW,
                    task=task,
                    question=(
                        f"I have drafted {node.key} {existing} times without finishing it. "
                        "Would you like me to keep revising, move on, or stop?"
                    ),
                    context=(
                        "Repeated drafting usually means the task is missing information "
                        "rather than that another pass will fix it."
                    ),
                    options=["Keep revising", "Move on and leave the draft", "Stop this run"],
                )
                await db.flush()
                return StepOutcome(
                    kind="WAITING",
                    run_status=AgentRunStatus.WAITING_FOR_USER,
                    detail=f"{node.key} has been drafted {existing} times.",
                    task_key=node.key,
                    decision_action=decision.action,
                )
            try:
                assert_artifact_budget(
                    limits,
                    await db.scalar(
                        select(func.count())
                        .select_from(AgentArtifact)
                        .where(AgentArtifact.run_id == run.id)
                    )
                    or 0,
                )
            except BudgetExceeded as exc:
                return await _fail_run(
                    db, run, user, code=exc.code, message=exc.message, category=exc.category
                )
            artifact = await _persist_artifact(
                db,
                run,
                task,
                title=str(result.payload.get("title") or node.key),
                artifact_type=AgentArtifactType(str(result.payload["artifact_type"])),
                content=str(result.payload.get("content") or ""),
                worker_name=worker.kind.value,
                user=user,
            )
            await _close_execution(db, execution, AgentExecutionStatus.SUCCESS, result.summary)
            execution.output = result.payload
            decision_row.outcome = "TOOL_CREATED_ARTIFACT"
            await db.flush()
            return StepOutcome(
                kind="ADVANCED",
                run_status=AgentRunStatus.RUNNING,
                detail=result.summary,
                task_key=node.key,
                artifact_id=artifact.id,
                decision_action=decision.action,
            )

        if decision.tool == "request_checkpoint":
            payload = result.payload
            raw_type = str(
                payload.get("checkpoint_type") or AgentCheckpointType.CLARIFICATION.value
            )
            checkpoint_type = AgentCheckpointType(raw_type)
            execution_status = (
                AgentExecutionStatus.NEEDS_APPROVAL
                if checkpoint_type in {AgentCheckpointType.APPROVAL, AgentCheckpointType.REVIEW}
                else AgentExecutionStatus.NEEDS_USER_INPUT
            )
            await _close_execution(db, execution, execution_status, decision.reason)
            checkpoint = await _create_checkpoint(
                db,
                run,
                question=str(payload.get("question") or decision.reason),
                checkpoint_type=checkpoint_type,
                task=task,
                context=payload.get("context"),
                options=payload.get("options"),
            )
            decision_row.outcome = "WAITING_FOR_USER"
            await db.flush()
            return StepOutcome(
                kind="WAITING",
                run_status=AgentRunStatus.WAITING_FOR_USER,
                detail=decision.reason,
                checkpoint_id=checkpoint.id,
                decision_action=decision.action,
                task_key=node.key,
            )

        # read_context: feed the result back and re-decide. The value is a
        # bounded slice of a section the runtime already held, so this can never
        # pull unbounded text into a prompt.
        tool_results.append(
            f"Tool result from read_context ({result.payload.get('section', '')}):\n"
            f"{result.payload.get('text', '').strip()}"
        )


#: How a structured tool status becomes a recorded invocation status. Both
#: ``SUCCESS`` and ``PARTIAL_SUCCESS`` count as a completed invocation; the
#: warning that made it partial is carried on the event, not lost.
_INVOCATION_STATUS_BY_TOOL_STATUS: Final[dict[AgentToolStatus, AgentToolInvocationStatus]] = {
    AgentToolStatus.SUCCESS: AgentToolInvocationStatus.SUCCESS,
    AgentToolStatus.PARTIAL_SUCCESS: AgentToolInvocationStatus.SUCCESS,
    AgentToolStatus.BLOCKED: AgentToolInvocationStatus.BLOCKED,
    AgentToolStatus.NEEDS_USER_INPUT: AgentToolInvocationStatus.BLOCKED,
    AgentToolStatus.FAILED: AgentToolInvocationStatus.FAILED,
    AgentToolStatus.RATE_LIMITED: AgentToolInvocationStatus.FAILED,
    AgentToolStatus.UNAVAILABLE: AgentToolInvocationStatus.FAILED,
}

#: The failure category a non-ok tool status maps to, so the recovery policy can
#: tell "ask the student" from "retry later" from "this will never work".
_FAILURE_CATEGORY_BY_TOOL_STATUS: Final[dict[AgentToolStatus, AgentFailureCategory]] = {
    AgentToolStatus.BLOCKED: AgentFailureCategory.VALIDATION_ERROR,
    AgentToolStatus.NEEDS_USER_INPUT: AgentFailureCategory.USER_INPUT_REQUIRED,
    AgentToolStatus.RATE_LIMITED: AgentFailureCategory.RATE_LIMITED,
    AgentToolStatus.UNAVAILABLE: AgentFailureCategory.UNSUPPORTED_OPERATION,
    AgentToolStatus.FAILED: AgentFailureCategory.INVALID_RESULT,
}


def _tool_cache_key(name: str | None, arguments: Mapping[str, Any]) -> str:
    """Stable key for a tool call so an identical repeat is served once.

    Canonical JSON with sorted keys, so ``{"a": 1, "b": 2}`` and ``{"b": 2, "a": 1}``
    collide as intended. Values are stringified so a non-JSON argument yields a
    stable key rather than raising.
    """
    return f"{name}\x00{json.dumps(dict(arguments), sort_keys=True, default=str)}"


async def _build_context(
    db: AsyncSession,
    run: AgentRun,
    user: User,
    plan: AcademicWorkPlan,
    assignment: Assignment,
    task: PlanTask | None,
    node: TaskNode,
) -> AgentContext:
    """Assemble the bounded context for this step.

    Pulls requirements, constraints and prior artifacts from the plan and this
    run so a task carries what it needs without re-reading the whole assignment.
    """
    if task is not None:
        requirement_links = list(
            await db.scalars(
                select(PlanTaskRequirement).where(
                    PlanTaskRequirement.task_id == task.id
                )
            )
        )
        dependencies = list(
            await db.scalars(
                select(PlanTaskDependency).where(
                    PlanTaskDependency.plan_id == plan.id,
                    PlanTaskDependency.successor_id == task.id,
                )
            )
        )
    else:
        requirement_links = []
        dependencies = []

    predecessor_titles: dict[str, str] = {}
    if dependencies:
        ids = [d.predecessor_id for d in dependencies]
        for row in await db.scalars(select(PlanTask).where(PlanTask.id.in_(ids))):
            predecessor_titles[row.key] = row.title

    prior_artifacts = [
        (a.title, a.content[:4_000])
        for a in await db.scalars(
            select(AgentArtifact)
            .where(AgentArtifact.run_id == run.id)
            .order_by(AgentArtifact.revision)
        )
        if task is None or a.task_id is None or a.task_id == task.id
    ]

    # Answers the student has already given are part of the step's context. The
    # checkpoint stored them, but the runtime used to drop them on resume, so a
    # clarification or an offered option changed nothing and the model could ask
    # the same question again. Keep only a short, task-scoped tail: old answers
    # are history, the most recent decisions are the ones that bind this step.
    answer_scope = (
        AgentCheckpoint.task_id == task.id
        if task is not None
        else AgentCheckpoint.task_id.is_(None)
    )
    answer_rows = list(
        await db.scalars(
            select(AgentCheckpoint)
            .where(
                AgentCheckpoint.run_id == run.id,
                AgentCheckpoint.status == AgentCheckpointStatus.RESOLVED.value,
                AgentCheckpoint.response.is_not(None),
                answer_scope,
            )
            .order_by(AgentCheckpoint.resolved_at.desc())
            .limit(3)
        )
    )
    student_answers = [
        (row.question, row.response or "")
        for row in reversed(answer_rows)
        if row.response
    ]

    # Phase 12 integration. Retrieval and approved memory are optional inputs:
    # if either is unavailable the step still runs on its plan context. This is
    # the same seam the context builder already exposes for reference material
    # and student guidance, so no new capability or permission is created.
    reference_material: list[tuple[str, str]] = []
    student_guidance: str | None = None
    if settings.memory_retrieval_enabled and settings.memory_agent_context_chars > 0:
        try:
            from app.modules.memory.retrieval import RetrievalFilters, search
            from app.modules.memory.service import memory_guidance

            query_bits = [assignment.title]
            if task is not None:
                query_bits.extend([task.title, task.description])
                query_bits.extend(task.acceptance_criteria)
            else:
                query_bits.append(node.key)
            query_text = " ".join(bit for bit in query_bits if bit).strip()[:1_000]
            if query_text:
                retrieved = await search(
                    db,
                    filters=RetrievalFilters(
                        workspace_id=assignment.workspace_id,
                        course_id=assignment.course_id,
                        assignment_id=assignment.id,
                    ),
                    query=query_text,
                    limit=4,
                    token_budget=max(64, settings.memory_agent_context_chars // 4),
                )
                reference_material = [
                    (f"{chunk.filename} — {chunk.locator()}", chunk.content)
                    for chunk in retrieved.chunks
                ]
            student_guidance = await memory_guidance(
                db,
                workspace_id=assignment.workspace_id,
                user_id=user.id,
                assignment_id=assignment.id,
                course_id=assignment.course_id,
                max_chars=max(0, settings.memory_agent_context_chars // 2),
            )
        except Exception as exc:  # noqa: BLE001 - retrieval must never break a run
            logger.warning(
                "agent_memory_retrieval_failed",
                extra={"run_id": str(run.id), "error_type": type(exc).__name__},
            )

    return assemble_context(
        run_id=run.id,
        task_key=node.key,
        task_title=task.title if task else node.key,
        task_description=task.description if task else "",
        task_type=node.type,
        acceptance_criteria=tuple(task.acceptance_criteria) if task else (),
        dependencies=[(key, title) for key, title in predecessor_titles.items()],
        requirements=[(link.requirement_key, "") for link in requirement_links],
        constraints=[],
        prior_artifacts=prior_artifacts,
        student_answers=student_answers,
        reference_material=reference_material,
        student_guidance=student_guidance,
        assignment_title=assignment.title,
        plan_title=plan.title,
        max_chars=settings.agent_max_context_chars,
    )


async def _attempt_number(db: AsyncSession, run: AgentRun, task: PlanTask | None) -> int:
    """Next attempt number for a task in this run.

    Derived from stored attempts rather than a counter column, so a restart cannot
    reset it and reuse attempt 1.
    """
    if task is None:
        return 1
    highest = await db.scalar(
        select(func.max(AgentTaskExecution.attempt)).where(
            AgentTaskExecution.run_id == run.id,
            AgentTaskExecution.task_id == task.id,
        )
    )
    return int(highest or 0) + 1


async def _record_step_failure(
    db: AsyncSession,
    run: AgentRun,
    user: User,
    execution: AgentTaskExecution,
    task: PlanTask | None,
    node: TaskNode,
    *,
    code: str,
    message: str,
    category: AgentFailureCategory,
    validation_errors: list[dict[str, Any]] | None = None,
    detail: str | None = None,
) -> StepOutcome:
    """Persist a failed attempt and decide whether to retry it."""
    started = execution.started_at
    execution.status = AgentExecutionStatus.FAILED.value
    execution.failure_category = category.value
    execution.error_code = code
    execution.error_message = message[:4_000]
    execution.validation_errors = validation_errors
    execution.completed_at = datetime.now(UTC)
    if started is not None:
        execution.duration_ms = int((execution.completed_at - started).total_seconds() * 1000)
    await db.flush()

    await _append_event(
        db,
        run,
        AgentEventType.TASK_FAILED,
        f"Attempt {execution.attempt} at {node.key} failed: {message[:200]}",
        metadata={
            "task_key": node.key,
            "attempt": execution.attempt,
            "category": category.value,
            "code": code,
            "detail": detail,
        },
        task_id=task.id if task else None,
        execution_id=execution.id,
    )

    limits = _limits_for(run)
    consecutive = await _consecutive_failures(db, run)
    if may_retry(limits, execution.attempt, consecutive):
        # Back off before the next attempt. The budget itself already bounds the
        # number of retries; the delay ensures a provider that just failed is not
        # immediately re-hit three times in the same tick, which is how a single
        # transient outage becomes three consecutive failures and a blocked run.
        await asyncio.sleep(limits.backoff_seconds(execution.attempt))
        if task is not None:
            task.status = AcademicTaskStatus.PENDING.value
        await _append_event(
            db,
            run,
            AgentEventType.TASK_RETRIED,
            f"Retrying {node.key}.",
            metadata={"task_key": node.key, "next_attempt": execution.attempt + 1},
            task_id=task.id if task else None,
        )
        return StepOutcome(kind="ADVANCED", run_status=AgentRunStatus.RUNNING, task_key=node.key)

    if task is not None:
        task.status = AcademicTaskStatus.BLOCKED.value
    await _set_status(db, run, AgentRunStatus.BLOCKED, reason=f"{node.key}: {message[:200]}")
    await _append_event(
        db,
        run,
        AgentEventType.TASK_BLOCKED,
        f"{node.key} is blocked: {message[:200]}",
        metadata={"task_key": node.key, "category": category.value},
        task_id=task.id if task else None,
    )
    await db.flush()
    return StepOutcome(
        kind="BLOCKED",
        run_status=AgentRunStatus.BLOCKED,
        detail=message,
        task_key=node.key,
    )


async def _consecutive_failures(db: AsyncSession, run: AgentRun) -> int:
    """How many attempts in a row have failed, ignoring successes.

    Counted from the execution ledger rather than kept on the run row so it is
    correct after a crash that lost the counter.
    """
    rows = list(
        await db.scalars(
            select(AgentTaskExecution.status)
            .where(AgentTaskExecution.run_id == run.id)
            .order_by(AgentTaskExecution.started_at.desc())
            .limit(settings.agent_max_consecutive_failures + 1)
        )
    )
    streak = 0
    for status in rows:
        if status in {
            AgentExecutionStatus.SUCCESS.value,
            AgentExecutionStatus.PARTIAL_SUCCESS.value,
        }:
            break
        streak += 1
    return streak


async def _tool_approval_state(
    db: AsyncSession, run_id: UUID, binding: str
) -> str:
    """How a specific operation binding was decided, or "pending" if never asked.

    The binding is stored on the PERMISSION checkpoint's ``context`` column, so
    the answer survives the process boundary between the pause and the resume
    replay: an approval given once covers this exact invocation, and a rejection
    keeps blocking this exact invocation no matter how many times the model
    retries it.
    """
    stmt = (
        select(AgentCheckpoint.status, AgentCheckpoint.response)
        .where(
            AgentCheckpoint.run_id == run_id,
            AgentCheckpoint.checkpoint_type == AgentCheckpointType.PERMISSION.value,
            AgentCheckpoint.context == binding,
            AgentCheckpoint.status.in_(
                [
                    AgentCheckpointStatus.PENDING.value,
                    AgentCheckpointStatus.RESOLVED.value,
                ]
            ),
        )
        .order_by(AgentCheckpoint.requested_at.desc())
        .limit(1)
    )
    row = (await db.execute(stmt)).first()
    if row is None:
        return "pending"
    status_value, response = row
    if status_value == AgentCheckpointStatus.RESOLVED.value:
        if response == "approved":
            return "approved"
        if response == "retry":
            # "Try that step again" is a request for another option, not a
            # refusal of the operation. Treat it as unanswered so the runtime
            # raises a fresh PERMISSION checkpoint instead of blocking.
            return "pending"
        return "rejected"
    return "pending"


def _tool_registration(tool_name: str, registry: ToolRegistry) -> Any | None:
    """The tool's registration, or None when the name is unknown here.

    An unknown name is not gated: it is rejected outright by ``invoke_tool``
    with ``ToolNotRegisteredError`` moments later, which is its own visible
    outcome.
    """
    return registry.lookup(tool_name)


async def _apply_decision(
    db: AsyncSession,
    run: AgentRun,
    user: User,
    plan: AcademicWorkPlan,
    task: PlanTask | None,
    node: TaskNode,
    execution: AgentTaskExecution,
    decision: Any,
    decision_row: AgentDecision,
    context: AgentContext,
    provider: LLMProvider | None,
    tools: ToolRegistry,
    executors: ExecutorRegistry,
    worker_name: str,
    limits: AgentLimits,
) -> StepOutcome:
    """Act on a validated decision."""
    action = decision.action

    if action == AgentAction.PAUSE_RUN:
        await _pause_run_internal(run, user, db, reason=decision.reason)
        return StepOutcome(
            kind="PAUSED",
            run_status=AgentRunStatus.PAUSED,
            detail=decision.reason,
            decision_action=action,
        )

    if action in {AgentAction.ASK_USER, AgentAction.REQUEST_APPROVAL}:
        checkpoint_type = decision.checkpoint_type or (
            AgentCheckpointType.APPROVAL
            if action == AgentAction.REQUEST_APPROVAL
            else AgentCheckpointType.CLARIFICATION
        )
        await _close_execution(
            db, execution, AgentExecutionStatus.NEEDS_USER_INPUT, decision.reason
        )
        checkpoint = await _create_checkpoint(
            db,
            run,
            question=decision.question or decision.reason,
            checkpoint_type=checkpoint_type,
            task=task,
            context=decision.expected_output,
            options=decision.checkpoint_options,
        )
        decision_row.outcome = "WAITING_FOR_USER"
        await db.flush()
        return StepOutcome(
            kind="WAITING",
            run_status=AgentRunStatus.WAITING_FOR_USER,
            detail=decision.reason,
            checkpoint_id=checkpoint.id,
            decision_action=action,
            task_key=node.key,
        )

    if action == AgentAction.MARK_BLOCKED:
        await _close_execution(db, execution, AgentExecutionStatus.BLOCKED, decision.reason)
        if task is not None:
            task.status = AcademicTaskStatus.BLOCKED.value
        reason = decision.blocked_reason or decision.reason
        await _set_status(db, run, AgentRunStatus.BLOCKED, reason=f"{node.key}: {reason[:200]}")
        decision_row.outcome = "BLOCKED"
        await _append_event(
            db,
            run,
            AgentEventType.TASK_BLOCKED,
            f"{node.key} is blocked: {reason[:200]}",
            metadata={"task_key": node.key, "reason": reason},
            task_id=task.id if task else None,
            execution_id=execution.id,
        )
        await db.flush()
        return StepOutcome(
            kind="BLOCKED",
            run_status=AgentRunStatus.BLOCKED,
            detail=reason,
            decision_action=action,
            task_key=node.key,
        )

    if action == AgentAction.RETRY_TASK:
        return await _record_step_failure(
            db,
            run,
            user,
            execution,
            task,
            node,
            code="AGENT_RETRY_REQUESTED",
            message=decision.reason,
            category=AgentFailureCategory.TRANSIENT_PROVIDER,
            detail="the agent asked for another attempt",
        )

    if action == AgentAction.COMPLETE_TASK:
        # Completion is a bookkeeping step, not a unit of work. Running the
        # executor here would mint a second draft for a task that already has one,
        # so the artifact count would report progress that never happened.
        await _close_execution(db, execution, AgentExecutionStatus.SUCCESS, decision.reason)
        decision_row.outcome = "TASK_COMPLETED"
        if task is not None:
            task.status = AcademicTaskStatus.COMPLETED.value
            await _append_event(
                db,
                run,
                AgentEventType.TASK_COMPLETED,
                f"Completed {node.key}.",
                metadata={"task_key": node.key},
                task_id=task.id,
                execution_id=execution.id,
            )
            await _audit_run(
                db,
                run,
                user,
                AuditEventType.AGENT_TASK_COMPLETED,
                entity_type="plan_task",
                entity_id=task.id,
                metadata={"task_key": node.key},
            )
        await db.flush()
        return StepOutcome(
            kind="ADVANCED",
            run_status=AgentRunStatus.RUNNING,
            detail=decision.reason,
            task_key=node.key,
            decision_action=action,
        )

    if action in {
        AgentAction.EXECUTE_TASK,
        AgentAction.CREATE_ARTIFACT,
        AgentAction.UPDATE_ARTIFACT,
    }:
        # Every action that produces work goes through the executor. The decision
        # may choose the artifact's title and type, but never its body: model text
        # is untrusted input, and a draft is a claim the executor stands behind.
        return await _execute_and_finish(
            db,
            run,
            user,
            task,
            node,
            execution,
            decision,
            decision_row,
            context,
            provider,
            executors,
            worker_name,
            limits,
            complete=False,
            title=decision.artifact_title,
            artifact_type=decision.artifact_type,
        )

    # REVIEW_RESULT: record the observation and let the loop continue.
    await _close_execution(db, execution, AgentExecutionStatus.PARTIAL_SUCCESS, decision.reason)
    decision_row.outcome = "REVIEWED"
    await db.flush()
    return StepOutcome(
        kind="ADVANCED",
        run_status=AgentRunStatus.RUNNING,
        detail=decision.reason,
        decision_action=action,
        task_key=node.key,
    )


async def _artifact_revisions(db: AsyncSession, run: AgentRun, task: PlanTask | None) -> int:
    """How many drafts this run has already produced for one task."""
    if task is None:
        return 0
    total = await db.scalar(
        select(func.count())
        .select_from(AgentArtifact)
        .where(AgentArtifact.run_id == run.id, AgentArtifact.task_id == task.id)
    )
    return int(total or 0)


async def _revision_limit(db: AsyncSession, run: AgentRun, task: PlanTask | None) -> int:
    """Draft allowance for a task, extended by explicit student choices.

    The default cap stops a model from spending the whole budget re-drafting.
    "Keep revising" is a person overriding that judgement for one more pass, so
    each such resolution on this task buys exactly one extra draft. Without this,
    the option changed nothing and the run re-asked the identical question.
    """
    if task is None:
        return MAX_REVISIONS_PER_TASK
    extensions = await db.scalar(
        select(func.count())
        .select_from(AgentCheckpoint)
        .where(
            AgentCheckpoint.run_id == run.id,
            AgentCheckpoint.task_id == task.id,
            AgentCheckpoint.checkpoint_type == AgentCheckpointType.REVIEW.value,
            AgentCheckpoint.status == AgentCheckpointStatus.RESOLVED.value,
            func.lower(AgentCheckpoint.response) == "keep revising",
        )
    )
    return MAX_REVISIONS_PER_TASK + int(extensions or 0)


def _charge_run(run: AgentRun, response: LLMResponse) -> None:
    """Add one provider call's usage to the run's totals.

    Charged from what the provider actually reports rather than from a fraction of
    the configured limit. A budget checked against estimated numbers is a budget
    that stops being believed the first time it is wrong, and a run that claims a
    cost it did not incur cannot be audited afterwards.
    """
    totals = dict(run.token_usage or {})
    for key, value in response.usage.as_dict().items():
        totals[key] = int(totals.get(key, 0)) + int(value)
    run.token_usage = totals
    # ``is not None`` rather than truthiness: a genuinely zero-cost call (a cached
    # or free-tier response) is a cost of zero and must be added, while an
    # unpriced deployment must leave the total alone. Both used to be skipped,
    # which is how a run could report 0.00 having spent nothing verifiable.
    if response.estimated_cost is not None:
        # ``or 0`` for the un-flushed case: the column default only applies on
        # INSERT, so a run built in memory and charged before its flush has None
        # here, and ``Decimal(str(None))`` raises rather than defaulting.
        run.estimated_cost = Decimal(str(run.estimated_cost or 0)) + Decimal(
            str(response.estimated_cost)
        )


def _decision_output_tokens(limits: AgentLimits) -> int:
    """Output-token allowance for a decision step.

    Split from the per-step ceiling by ``decision_token_ratio`` because deciding
    and producing are not the same task and were never given separate budgets: a
    decision is a small structured object, work product is a document. Charging
    both the full ceiling would let every decision reserve as much output as the
    task it was deciding on, which over a long run is most of the budget spent on
    permission slips.

    At least 256 tokens regardless of ratio. A decision that cannot fit in the
    allowance cannot be expressed at all, and a run that fails on a budget
    arithmetic detail rather than a real limit is a worse failure than one that
    spends slightly more than planned.
    """
    ceiling = int(limits.max_output_tokens_per_step * limits.decision_token_ratio)
    return max(256, min(ceiling, limits.max_output_tokens_per_step))


def _gate_provider_call(
    run: AgentRun,
    limits: AgentLimits,
    provider: LLMProvider,
    request: LLMRequest,
) -> None:
    """Refuse a provider call that breaches a budget, before it is made.

    One helper for both call sites because a budget checked in one place and not
    the other is not a budget. It measures the prompt that is about to be sent
    rather than what comes back, prices it against the model actually configured
    for the call, and projects the completion at its own ceiling so a run cannot
    spend its remaining budget four times over in a single call.

    Raises :class:`BudgetExceeded`; the caller converts that into a terminal
    structured failure.
    """
    pricing = provider.pricing()
    assert_priced_model(pricing, provider.model)

    prompt_tokens = approximate_tokens(request.messages)
    assert_input_token_budget(limits, prompt_tokens)

    spent = Decimal(str(run.estimated_cost or 0))
    assert_token_budget(limits, int((run.token_usage or {}).get("total_tokens", 0)), prompt_tokens)

    output_ceiling = min(request.max_output_tokens, limits.max_output_tokens_per_step)
    assert_cost_budget(limits, spent, estimate_step_cost(pricing, prompt_tokens, output_ceiling))


async def _close_execution(
    db: AsyncSession,
    execution: AgentTaskExecution,
    status: AgentExecutionStatus,
    reason: str,
) -> None:
    """Finish an execution row, accounting for its cost and duration."""
    execution.status = status.value
    execution.summary = reason[:1_000]
    execution.completed_at = datetime.now(UTC)
    if execution.started_at is not None:
        execution.duration_ms = int(
            (execution.completed_at - execution.started_at).total_seconds() * 1000
        )
    await db.flush()


async def _execute_and_finish(
    db: AsyncSession,
    run: AgentRun,
    user: User,
    task: PlanTask | None,
    node: TaskNode,
    execution: AgentTaskExecution,
    decision: Any,
    decision_row: AgentDecision,
    context: AgentContext,
    provider: LLMProvider | None,
    executors: ExecutorRegistry,
    worker_name: str,
    limits: AgentLimits,
    *,
    complete: bool,
    title: str | None = None,
    artifact_type: AgentArtifactType | None = None,
) -> StepOutcome:
    """Run the executor and record what it produced."""
    kind = executors.executor_for_task(node.type)
    execution.executor = kind.value

    if provider is None:
        result = await executors.get(kind).execute(
            ExecutionRequest(
                run_id=run.id,
                task_id=execution.task_id,
                task_key=node.key,
                task_type=node.type,
                task_title=task.title if task else node.key,
                task_description=task.description if task else "",
                acceptance_criteria=tuple(task.acceptance_criteria) if task else (),
                attempt=execution.attempt,
            )
        )
    else:
        try:
            request = build_execution_request(
                context,
                task_title=task.title if task else node.key,
                task_type=node.type,
                max_output_tokens=limits.max_output_tokens_per_step,
            )
            _gate_provider_call(run, limits, provider, request)
            response = await asyncio.wait_for(
                provider.complete(request),
                timeout=limits.step_timeout_seconds,
            )
            payload = parse_execution_output(response.content)
            # A provider asked for work product may answer with JSON or with prose.
            # Both are usable: the prose *is* the work product, so it becomes the
            # artifact body rather than being discarded as unparseable. Returning
            # nothing here would silently end every provider-driven run with zero
            # artifacts, which is the product's actual output.
            content = str(payload.get("content") or "").strip() or response.content.strip()
            result = ExecutionResult(
                status=AgentExecutionStatus.SUCCESS,
                summary=str(payload.get("summary") or f"Produced work for {node.key}."),
                output=payload,
                artifact=ArtifactDraft(
                    title=task.title if task else node.key,
                    artifact_type=artifact_type or artifact_type_for_task(node.type),
                    content=content,
                ),
            )
            execution.model = response.model
            execution.token_usage = response.usage.as_dict()
            _charge_run(run, response)
        except BudgetExceeded:
            # The decision-path gate handles budget exhaustion with a run
            # failure; leaving this path unhandled let a raised cap from the
            # execution call escape execute_run as a bare 500, stranding the
            # run RUNNING on the provider's money.
            return await _fail_run(
                db,
                run,
                user,
                code="AGENT_BUDGET_EXHAUSTED",
                message="This run exhausted its budget while producing the work product.",
                category=AgentFailureCategory.RESOURCE_LIMIT,
            )
        except (TimeoutError, LLMError):
            return await _record_step_failure(
                db,
                run,
                user,
                execution,
                task,
                node,
                code="AGENT_EXECUTION_PROVIDER_ERROR",
                message="The model failed while producing the work product.",
                category=AgentFailureCategory.TRANSIENT_PROVIDER,
            )

    if not result.succeeded:
        await _close_execution(db, execution, result.status, result.summary)
        decision_row.outcome = "EXECUTION_FAILED"
        return await _record_step_failure(
            db,
            run,
            user,
            execution,
            task,
            node,
            code=result.error_code or "AGENT_EXECUTION_FAILED",
            message=result.summary,
            category=result.failure_category or AgentFailureCategory.SYSTEM_ERROR,
        )

    artifact_id: UUID | None = None
    if result.artifact is not None:
        # A model that keeps drafting without ever completing the task is
        # spinning, not working. Revisions accumulate so nothing is lost, but
        # spending the whole step budget on one task would quietly cost the
        # student real money for no additional value. After the cap, ask.
        existing = await _artifact_revisions(db, run, task)
        if existing >= await _revision_limit(db, run, task):
            await _close_execution(db, execution, AgentExecutionStatus.SUCCESS, result.summary)
            decision_row.outcome = "REVISION_LIMIT_REACHED"
            await _create_checkpoint(
                db,
                run,
                checkpoint_type=AgentCheckpointType.REVIEW,
                task=task,
                question=(
                    f"I have drafted {node.key} {existing} times without finishing it. "
                    "Would you like me to keep revising, move on, or stop?"
                ),
                context=(
                    "Repeated drafting usually means the task is missing information "
                    "rather than that another pass will fix it."
                ),
                options=["Keep revising", "Move on and leave the draft", "Stop this run"],
            )
            await db.flush()
            return StepOutcome(
                kind="WAITING",
                run_status=AgentRunStatus.WAITING_FOR_USER,
                detail=f"{node.key} has been drafted {existing} times.",
                task_key=node.key,
                decision_action=decision.action,
            )
        try:
            assert_artifact_budget(
                limits,
                await db.scalar(
                    select(func.count())
                    .select_from(AgentArtifact)
                    .where(AgentArtifact.run_id == run.id)
                )
                or 0,
            )
            artifact = await _persist_artifact(
                db,
                run,
                task,
                title=title or result.artifact.title,
                artifact_type=artifact_type or result.artifact.artifact_type,
                content=result.artifact.content,
                metadata=result.artifact.metadata,
                deliverable_key=result.artifact.deliverable_key,
                worker_name=worker_name,
                user=user,
            )
            artifact_id = artifact.id
        except BudgetExceeded as exc:
            return await _fail_run(
                db, run, user, code=exc.code, message=exc.message, category=exc.category
            )

    await _close_execution(db, execution, AgentExecutionStatus.SUCCESS, result.summary)
    execution.output = result.output

    if complete and task is not None:
        task.status = AcademicTaskStatus.COMPLETED.value
        decision_row.outcome = "TASK_COMPLETED"
        await _append_event(
            db,
            run,
            AgentEventType.TASK_COMPLETED,
            f"Completed {node.key}.",
            metadata={
                "task_key": node.key,
                "artifact_id": str(artifact_id) if artifact_id else None,
            },
            task_id=task.id,
            execution_id=execution.id,
        )
        await _audit_run(
            db,
            run,
            user,
            AuditEventType.AGENT_TASK_COMPLETED,
            entity_type="plan_task",
            entity_id=task.id,
            metadata={"task_key": node.key},
        )
    else:
        decision_row.outcome = "TASK_EXECUTED"

    await db.flush()
    return StepOutcome(
        kind="ADVANCED",
        run_status=AgentRunStatus.RUNNING,
        detail=result.summary,
        task_key=node.key,
        artifact_id=artifact_id,
        decision_action=decision.action,
    )


# ---------------------------------------------------------------------------
# Terminal transitions
# ---------------------------------------------------------------------------


async def _fail_run(
    db: AsyncSession,
    run: AgentRun,
    user: User,
    *,
    code: str,
    message: str,
    category: AgentFailureCategory,
) -> StepOutcome:
    """Fail a run with an explanation a student can act on.

    Pending checkpoints are closed, because a failed run will never answer them
    and a question that will never be answered is worse than no question.
    """
    run.error_code = code
    run.error_message = message[:4_000]
    run.error_category = category.value
    await _set_status(db, run, AgentRunStatus.FAILED, reason=message[:200])
    if run.started_at is not None:
        run.duration_ms = _elapsed_ms(run.started_at)
    await _resolve_open_checkpoints(
        db, run, user, resolution="The run failed before this was answered."
    )
    await _append_event(
        db,
        run,
        AgentEventType.RUN_FAILED,
        message[:400],
        metadata={"code": code, "category": category.value},
    )
    await _audit_run(
        db,
        run,
        user,
        AuditEventType.AGENT_RUN_FAILED,
        entity_type="agent_run",
        metadata={"code": code, "category": category.value},
    )
    await db.flush()
    return StepOutcome(kind="FAILED", run_status=AgentRunStatus.FAILED, detail=message)


async def _pause_run_internal(
    run: AgentRun, user: User, db: AsyncSession, *, reason: str
) -> AgentRun:
    await _set_status(db, run, AgentRunStatus.PAUSED, reason=reason)
    await _append_event(db, run, AgentEventType.RUN_PAUSED, reason, metadata={"reason": reason})
    await _audit_run(
        db,
        run,
        user,
        AuditEventType.AGENT_RUN_PAUSED,
        entity_type="agent_run",
        metadata={"reason": reason},
    )
    await db.flush()
    return run


async def _finish_run(
    db: AsyncSession,
    run: AgentRun,
    user: User,
    selection: Selection,
    nodes: Sequence[TaskNode],
    *,
    complete: bool,
) -> StepOutcome:
    """Complete or block a run depending on whether work actually remains."""
    counts = progress(nodes)
    if complete:
        await _set_status(db, run, AgentRunStatus.COMPLETED, reason=None)
        run.duration_ms = _elapsed_ms(run.started_at)
        if run.plan_id is not None:
            plan = await db.get(AcademicWorkPlan, run.plan_id)
            if plan is not None and plan.status in {
                "IN_PROGRESS",
                "APPROVED",
                "DRAFT",
                "READY_FOR_REVIEW",
            }:
                from app.models.enums import PlanStatus

                plan.status = PlanStatus.COMPLETED.value
        await _append_event(
            db,
            run,
            AgentEventType.RUN_COMPLETED,
            f"Completed {counts['completed']} of {counts['total']} tasks.",
            metadata=counts,
        )
        await _audit_run(
            db,
            run,
            user,
            AuditEventType.AGENT_RUN_COMPLETED,
            entity_type="agent_run",
            metadata=counts,
        )
        await db.flush()
        # Phase 10: every completed run's work is verified. The pipeline runs
        # inside the same session and its own failure is recorded as a FAILED
        # verification run — it can never flip the agent run's own status, so a
        # broken validator can't turn completed academic work into a "failed
        # agent run" (or vice versa: an unverified run is still completed).
        await _verify_completed_run(db, run, user)
        return StepOutcome(
            kind="COMPLETED",
            run_status=AgentRunStatus.COMPLETED,
            detail=f"Completed {counts['completed']} tasks.",
        )

    reason = selection.blocked_reason or "No task is executable."
    await _set_status(db, run, AgentRunStatus.BLOCKED, reason=reason[:200])
    await _append_event(db, run, AgentEventType.TASK_BLOCKED, reason[:400], metadata=counts)
    await db.flush()
    return StepOutcome(kind="BLOCKED", run_status=AgentRunStatus.BLOCKED, detail=reason)


async def _verify_completed_run(db: AsyncSession, run: AgentRun, user: User) -> None:
    """Verify the artifacts a completed run produced (Phase 10).

    Idempotent per run: ``agent_run:<id>`` prevents duplicate verification when
    the recovery worker replays a run. Failure of the verification pipeline is
    logged and audited but never re-raised — it must not change the agent run's
    own already-persisted terminal state.
    """
    from app.modules.verification import service as verification_service

    try:
        if run.assignment_id is None:
            return
        assignment = await db.get(Assignment, run.assignment_id)
        if assignment is None:
            return
        # The run wrote drafts; verification reads the active revision. Promote
        # them first, or the rubric would grade aggregate evidence instead of the
        # work this run actually produced.
        await verification_service.activate_run_artifacts(run, db)
        artifacts = await verification_service.load_active_artifacts(assignment, db)
        run_artifacts = [a for a in artifacts if a.run_id == run.id]
        scoped_ids = frozenset(a.id for a in run_artifacts) or None
        await verification_service.trigger_verification(
            assignment,
            user,
            db,
            scope_kind="ARTIFACT" if scoped_ids else "FULL",
            artifact_ids=scoped_ids,
            agent_run_id=run.id,
            idempotency_key=f"agent_run:{run.id}",
        )
    except Exception:
        logger.exception("Post-run verification failed for run %s", run.id)


# ---------------------------------------------------------------------------
# Read models
# ---------------------------------------------------------------------------


async def load_run_detail(run: AgentRun, db: AsyncSession) -> dict[str, Any]:
    """Assemble everything the workspace needs in a fixed number of queries."""
    from app.schemas.agent import (
        AgentArtifactResponse,
        AgentCheckpointResponse,
        AgentDecisionResponse,
        AgentEventResponse,
        AgentExecutionResponse,
        AgentTaskResponse,
        AgentToolInvocationResponse,
    )

    tasks: list[AgentTaskResponse] = []
    nodes: tuple[TaskNode, ...] = ()
    if run.plan_id is not None:
        plan = await db.get(AcademicWorkPlan, run.plan_id)
        if plan is not None:
            nodes = await _task_nodes(db, plan)
        approval_keys = approval_required_keys(nodes)
        for node in nodes:
            row = await _task_by_key(db, run.plan_id, node.key)
            if row is None:
                continue
            rows = list(
                await db.scalars(
                    select(AgentTaskExecution)
                    .where(
                        AgentTaskExecution.run_id == run.id,
                        AgentTaskExecution.task_id == row.id,
                    )
                    .order_by(AgentTaskExecution.attempt)
                )
            )
            latest = rows[-1] if rows else None
            artifact_ids = [a.id for a in run.artifacts if a.task_id == row.id]
            tasks.append(
                AgentTaskResponse(
                    id=row.id,
                    key=row.key,
                    title=row.title,
                    type=row.type,
                    status=row.status,
                    priority=row.priority,
                    position=row.position,
                    attempted=bool(rows),
                    attempts=len(rows),
                    last_status=latest.status if latest else None,
                    last_summary=latest.summary if latest else None,
                    artifact_ids=artifact_ids,
                    can_auto_complete=row.key not in approval_keys,
                )
            )

    executions = [
        AgentExecutionResponse.model_validate(row)
        for row in sorted(
            await db.scalars(
                select(AgentTaskExecution)
                .where(AgentTaskExecution.run_id == run.id)
                .order_by(AgentTaskExecution.started_at)
            ),
            key=lambda r: r.started_at,
        )
    ]
    artifacts = [AgentArtifactResponse.model_validate(a) for a in run.artifacts]
    checkpoints = [
        AgentCheckpointResponse.model_validate(c)
        for c in sorted(run.checkpoints, key=lambda c: c.requested_at)
    ]
    events = [
        AgentEventResponse.model_validate(e)
        for e in sorted(run.events, key=lambda e: (e.sequence, e.created_at))
    ]
    decisions = [
        AgentDecisionResponse.model_validate(d)
        for d in sorted(run.decisions, key=lambda d: (d.iteration, d.slot))
    ]
    tool_invocations = [
        AgentToolInvocationResponse.model_validate(i)
        for i in sorted(run.tool_invocations, key=lambda i: (i.created_at, i.tool_name))
    ]

    status = parse_status(run.status)
    pending = await pending_checkpoint(run, db)
    counts = progress(nodes) if nodes else None

    # Context provenance, flattened from the CONTEXT_BUILT events. Kept on the
    # event rather than on the run so the record stays append-only: each step's
    # decision input is recorded as it happened, never rewritten afterwards.
    context_provenance: list[dict[str, Any]] = []
    for event in sorted(run.events, key=lambda e: e.sequence):
        if event.event_type != AgentEventType.CONTEXT_BUILT.value:
            continue
        task_key = event.metadata_json.get("task_key")
        for entry in event.metadata_json.get("provenance") or []:
            context_provenance.append({**entry, "task_key": task_key})

    return {
        "id": run.id,
        "assignment_id": run.assignment_id,
        "plan_id": run.plan_id,
        "plan_version": run.plan_version,
        "status": status,
        "mode": run.mode,
        "paused_reason": run.paused_reason,
        "error_code": run.error_code,
        "error_message": run.error_message,
        "error_category": run.error_category,
        "model": run.model,
        "model_tier": run.model_tier,
        "routing_reason": run.routing_reason,
        "iteration_count": run.iteration_count,
        "max_iterations": run.max_iterations,
        "max_cost": float(run.max_cost),
        "estimated_cost": float(run.estimated_cost),
        "token_usage": run.token_usage,
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "duration_ms": run.duration_ms,
        "created_at": run.created_at,
        "updated_at": run.updated_at,
        "progress": counts,
        "awaiting_checkpoint_id": pending.id if pending else None,
        "can_resume": status
        in {AgentRunStatus.PAUSED, AgentRunStatus.WAITING_FOR_USER, AgentRunStatus.BLOCKED},
        "can_retry": status == AgentRunStatus.FAILED,
        "tasks": tasks,
        "executions": executions,
        "artifacts": artifacts,
        "checkpoints": checkpoints,
        "events": events,
        "decisions": decisions,
        "tool_invocations": tool_invocations,
        "context_provenance": context_provenance,
    }


async def run_tool_invocations(run: AgentRun, db: AsyncSession, *, limit: int = 500) -> list[Any]:
    """Every tool call this run made, including the ones it blocked.

    Returned as response models rather than handle-only rows so the endpoint's
    declared contract is checked here. Ordering is stable (time, then name) so two
    identical calls read the same way twice. A limit bounds the response: a long
    run's full audit trail is paged from here rather than returned in one body.
    """
    from app.schemas.agent import AgentToolInvocationResponse

    rows = await db.scalars(
        select(AgentToolInvocation)
        .where(AgentToolInvocation.run_id == run.id)
        .order_by(AgentToolInvocation.created_at, AgentToolInvocation.tool_name)
        .limit(limit)
    )
    return [AgentToolInvocationResponse.model_validate(row) for row in rows]


async def run_tool_usage(run: AgentRun, db: AsyncSession) -> list[dict[str, Any]]:
    """Per-tool totals for this run: how often each tool was called and how it went.

    The invocation log answers "what happened"; this answers "which tools carried
    the run". Blocked calls are counted separately because a blocked tool is a
    boundary doing its job, not a failure of the tool.
    """
    rows = await db.scalars(
        select(AgentToolInvocation)
        .where(AgentToolInvocation.run_id == run.id)
        .order_by(AgentToolInvocation.created_at)
    )
    usage: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry = usage.setdefault(
            row.tool_name,
            {
                "tool_name": row.tool_name,
                "call_count": 0,
                "succeeded": 0,
                "failed": 0,
                "blocked": 0,
                "last_used_at": row.created_at,
            },
        )
        entry["call_count"] += 1
        if row.status == AgentToolInvocationStatus.SUCCESS.value:
            entry["succeeded"] += 1
        elif row.status == AgentToolInvocationStatus.FAILED.value:
            entry["failed"] += 1
        else:
            entry["blocked"] += 1
        entry["last_used_at"] = row.created_at
    return list(usage.values())


RUN_LOADERS = (
    selectinload(AgentRun.executions),
    selectinload(AgentRun.artifacts),
    selectinload(AgentRun.checkpoints),
    selectinload(AgentRun.events),
    selectinload(AgentRun.decisions),
    selectinload(AgentRun.tool_invocations),
)


async def load_run_with_details(
    assignment_id: UUID, run_id: UUID, user_id: UUID, db: AsyncSession
) -> AgentRun:
    """Load a run with the collections the detail response needs."""
    result = await db.execute(
        select(AgentRun)
        .where(AgentRun.id == run_id, AgentRun.assignment_id == assignment_id)
        .options(*RUN_LOADERS)
    )
    run = result.scalar_one_or_none()
    if run is None:
        raise AppError(404, "AGENT_RUN_NOT_FOUND", "Agent run not found.")
    return run


get_run_by_id = load_owned_run_by_id
