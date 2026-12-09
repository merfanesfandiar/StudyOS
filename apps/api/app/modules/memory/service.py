"""Memory lifecycle: create, list, edit, review, delete, expire, and conflict.

All reads and writes are keyed by ``(workspace_id, user_id)``. A memory is the
student's own record even when it is about a shared course, so another workspace
member cannot read or change it. Conflicts are not resolved by last-write-wins:
a different value for the same key under the same scope is written as a pending
row and the previously approved value stays active until a human approves the
change.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.models import AcademicMemory, User
from app.models.enums import (
    AuditEventType,
    MemoryCategory,
    MemoryReviewStatus,
    MemoryScope,
    MemorySourceType,
)
from app.models.identifiers import time_ordered_uuid
from app.modules.memory.policy import policy_for, validate_memory
from app.modules.memory.schemas import MemoryCreateRequest, MemoryUpdateRequest
from app.services.events import record_audit


@dataclass(slots=True)
class MemoryPage:
    items: list[AcademicMemory]
    total: int


def memory_warnings(memory: AcademicMemory) -> list[str]:
    warnings: list[str] = []
    if memory.review_status == MemoryReviewStatus.PENDING.value:
        warnings.append("Pending your review; the previous value remains active until approved.")
    if memory.source_type == MemorySourceType.LLM_SUMMARY.value:
        warnings.append("Written by a model, not stated by you.")
    if memory.source_type == MemorySourceType.SOURCE_EVIDENCE.value:
        warnings.append("Points at stored evidence; it is not a fact about you.")
    if memory.sensitivity == "SENSITIVE":
        warnings.append("Sensitive entry; visible only to you.")
    return warnings


def memory_response_dict(memory: AcademicMemory) -> dict[str, Any]:
    return {
        "id": str(memory.id),
        "workspace_id": str(memory.workspace_id),
        "category": memory.category,
        "scope": memory.scope,
        "key": memory.key,
        "value": memory.value,
        "structured_value": memory.structured_value,
        "source_type": memory.source_type,
        "source_ref": memory.source_ref,
        "confidence": memory.confidence,
        "sensitivity": memory.sensitivity,
        "consent_granted": memory.consent_granted,
        "review_status": memory.review_status,
        "course_id": str(memory.course_id) if memory.course_id else None,
        "assignment_id": str(memory.assignment_id) if memory.assignment_id else None,
        "reviewed_at": memory.reviewed_at,
        "superseded_by_id": (
            str(memory.superseded_by_id) if memory.superseded_by_id else None
        ),
        "expires_at": memory.expires_at,
        "created_at": memory.created_at,
        "updated_at": memory.updated_at,
        "warnings": memory_warnings(memory),
    }


def _scope_filter(
    scope: MemoryScope, course_id: UUID | None, assignment_id: UUID | None
) -> ColumnElement[bool]:
    return (
        (AcademicMemory.scope == scope.value)
        & (AcademicMemory.course_id == course_id)
        & (AcademicMemory.assignment_id == assignment_id)
    )


async def _active_duplicate(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    user_id: UUID,
    category: MemoryCategory,
    scope: MemoryScope,
    key: str,
    course_id: UUID | None,
    assignment_id: UUID | None,
    now: datetime,
) -> AcademicMemory | None:
    stmt = select(AcademicMemory).where(
        AcademicMemory.workspace_id == workspace_id,
        AcademicMemory.user_id == user_id,
        AcademicMemory.category == category.value,
        AcademicMemory.key == key,
        _scope_filter(scope, course_id, assignment_id),
        AcademicMemory.review_status.in_(
            [MemoryReviewStatus.APPROVED.value, MemoryReviewStatus.PENDING.value]
        ),
        or_(AcademicMemory.expires_at.is_(None), AcademicMemory.expires_at > now),
    )
    return cast(
        AcademicMemory | None,
        await db.scalar(stmt.order_by(AcademicMemory.created_at.desc()).limit(1)),
    )


async def create_memory(
    db: AsyncSession,
    *,
    user: User,
    workspace_id: UUID,
    payload: MemoryCreateRequest,
    course_id: UUID | None = None,
    assignment_id: UUID | None = None,
    settings: Settings | None = None,
) -> tuple[AcademicMemory, list[str]]:
    config = settings or get_settings()
    now = datetime.now(UTC)
    # The category owns its default scope. Falling back to USER here used to
    # reject assignment/course/semantic writes that did not repeat the default
    # the policy had already chosen for them.
    scope = payload.scope or policy_for(payload.category).default_scope
    if scope == MemoryScope.COURSE:
        course_id = payload.course_id or course_id
    elif scope == MemoryScope.ASSIGNMENT:
        assignment_id = payload.assignment_id or assignment_id
    else:
        course_id = None
        assignment_id = None
    if scope == MemoryScope.COURSE and course_id is None:
        raise AppError(422, "MEMORY_COURSE_REQUIRED", "A course-scoped memory needs a course.")
    if scope == MemoryScope.ASSIGNMENT and assignment_id is None:
        raise AppError(
            422, "MEMORY_ASSIGNMENT_REQUIRED", "An assignment-scoped memory needs an assignment."
        )

    validated = validate_memory(
        category=payload.category,
        scope=scope,
        source_type=payload.source_type,
        key=payload.key,
        value=payload.value,
        source_ref=payload.source_ref,
        consent_granted=payload.consent_granted,
        sensitivity=payload.sensitivity.value if payload.sensitivity else None,
        course_id=course_id,
        assignment_id=assignment_id,
        settings=config,
    )

    existing = await _active_duplicate(
        db,
        workspace_id=workspace_id,
        user_id=user.id,
        category=payload.category,
        scope=scope,
        key=payload.key,
        course_id=course_id,
        assignment_id=assignment_id,
        now=now,
    )
    warnings = list(validated.warnings)
    if existing is not None and existing.value == payload.value:
        return existing, ["This is already recorded; no new entry was created."]

    review_status = validated.review_status
    if existing is not None and existing.review_status == MemoryReviewStatus.APPROVED.value:
        # The student is the authority for their own profile, but changing a
        # value that was already trusted should be visible. The new row starts
        # pending and the old one stays active until approval.
        review_status = MemoryReviewStatus.PENDING.value
        warnings.append(
            "A different value is already recorded. The new entry is pending review "
            "and the existing value remains active until you approve it."
        )

    memory = AcademicMemory(
        id=time_ordered_uuid(),
        workspace_id=workspace_id,
        user_id=user.id,
        category=payload.category.value,
        scope=scope.value,
        course_id=course_id,
        assignment_id=assignment_id,
        key=payload.key,
        value=payload.value,
        structured_value=payload.structured_value,
        source_type=validated.source_type.value,
        source_ref=payload.source_ref,
        confidence=payload.confidence,
        sensitivity=validated.sensitivity,
        consent_granted=validated.consent_granted,
        review_status=review_status,
        reviewed_by_id=user.id if review_status == MemoryReviewStatus.APPROVED.value else None,
        reviewed_at=now if review_status == MemoryReviewStatus.APPROVED.value else None,
        expires_at=validated.expires_at,
    )
    db.add(memory)
    await db.flush()
    await record_audit(
        db,
        user_id=user.id,
        workspace_id=workspace_id,
        assignment_id=assignment_id,
        event_type=AuditEventType.MEMORY_CREATED,
        entity_type="AcademicMemory",
        entity_id=memory.id,
        metadata={
            "category": memory.category,
            "scope": memory.scope,
            "source_type": memory.source_type,
            "review_status": memory.review_status,
            "sensitivity": memory.sensitivity,
            # The key and value are deliberately not in the audit metadata.
        },
    )
    return memory, warnings


async def get_memory(
    db: AsyncSession, *, memory_id: UUID, workspace_id: UUID, user_id: UUID
) -> AcademicMemory:
    memory = await db.scalar(
        select(AcademicMemory).where(
            AcademicMemory.id == memory_id,
            AcademicMemory.workspace_id == workspace_id,
            AcademicMemory.user_id == user_id,
        )
    )
    if memory is None:
        raise AppError(404, "MEMORY_NOT_FOUND", "Memory entry not found.")
    return memory


async def list_memories(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    user_id: UUID,
    category: MemoryCategory | None = None,
    scope: MemoryScope | None = None,
    assignment_id: UUID | None = None,
    course_id: UUID | None = None,
    include_expired: bool = False,
    page: int = 1,
    page_size: int = 50,
    settings: Settings | None = None,
) -> MemoryPage:
    _ = settings
    now = datetime.now(UTC)
    conditions = [
        AcademicMemory.workspace_id == workspace_id,
        AcademicMemory.user_id == user_id,
    ]
    if category is not None:
        conditions.append(AcademicMemory.category == category.value)
    if scope is not None:
        conditions.append(AcademicMemory.scope == scope.value)
    if assignment_id is not None:
        conditions.append(AcademicMemory.assignment_id == assignment_id)
    if course_id is not None:
        conditions.append(AcademicMemory.course_id == course_id)
    if not include_expired:
        conditions.append(
            or_(AcademicMemory.expires_at.is_(None), AcademicMemory.expires_at > now)
        )
    total = await db.scalar(
        select(func.count(AcademicMemory.id)).where(*conditions)
    )
    rows = list(
        await db.scalars(
            select(AcademicMemory)
            .where(*conditions)
            .order_by(AcademicMemory.created_at.desc())
            .offset(max(0, page - 1) * page_size)
            .limit(min(page_size, 200))
        )
    )
    return MemoryPage(items=rows, total=total or 0)


async def update_memory(
    db: AsyncSession,
    *,
    memory: AcademicMemory,
    payload: MemoryUpdateRequest,
    user: User,
    settings: Settings | None = None,
) -> tuple[AcademicMemory, list[str]]:
    config = settings or get_settings()
    if memory.review_status in {
        MemoryReviewStatus.SUPERSEDED.value,
        MemoryReviewStatus.REJECTED.value,
    }:
        raise AppError(
            409,
            "MEMORY_NOT_EDITABLE",
            "A rejected or superseded memory cannot be edited. Create a new entry instead.",
        )
    new_value = payload.value if payload.value is not None else memory.value
    consent = (
        payload.consent_granted
        if payload.consent_granted is not None
        else memory.consent_granted
    )
    sensitivity = (
        payload.sensitivity.value
        if payload.sensitivity is not None
        else memory.sensitivity
    )
    validated = validate_memory(
        category=MemoryCategory(memory.category),
        scope=MemoryScope(memory.scope),
        source_type=MemorySourceType(memory.source_type),
        key=memory.key,
        value=new_value,
        source_ref=memory.source_ref,
        consent_granted=consent,
        sensitivity=sensitivity,
        course_id=memory.course_id,
        assignment_id=memory.assignment_id,
        settings=config,
    )
    memory.value = new_value
    if payload.structured_value is not None:
        memory.structured_value = payload.structured_value
    memory.consent_granted = validated.consent_granted
    memory.sensitivity = validated.sensitivity
    memory.review_status = validated.review_status
    memory.reviewed_by_id = (
        user.id if validated.review_status == MemoryReviewStatus.APPROVED.value else None
    )
    memory.reviewed_at = (
        datetime.now(UTC)
        if validated.review_status == MemoryReviewStatus.APPROVED.value else None
    )
    memory.updated_at = datetime.now(UTC)
    if memory.review_status == MemoryReviewStatus.APPROVED.value:
        siblings = list(
            await db.scalars(
                select(AcademicMemory).where(
                    AcademicMemory.workspace_id == memory.workspace_id,
                    AcademicMemory.user_id == memory.user_id,
                    AcademicMemory.category == memory.category,
                    AcademicMemory.key == memory.key,
                    _scope_filter(
                        MemoryScope(memory.scope), memory.course_id, memory.assignment_id
                    ),
                    AcademicMemory.id != memory.id,
                    AcademicMemory.review_status == MemoryReviewStatus.APPROVED.value,
                )
            )
        )
        for sibling in siblings:
            sibling.review_status = MemoryReviewStatus.SUPERSEDED.value
            sibling.superseded_by_id = memory.id
            sibling.updated_at = memory.updated_at
    await db.flush()
    await record_audit(
        db,
        user_id=user.id,
        workspace_id=memory.workspace_id,
        assignment_id=memory.assignment_id,
        event_type=AuditEventType.MEMORY_UPDATED,
        entity_type="AcademicMemory",
        entity_id=memory.id,
        metadata={"review_status": memory.review_status, "sensitivity": memory.sensitivity},
    )
    return memory, list(validated.warnings)


async def review_memory(
    db: AsyncSession,
    *,
    memory: AcademicMemory,
    status: str,
    user: User,
) -> AcademicMemory:
    if memory.review_status != MemoryReviewStatus.PENDING.value:
        raise AppError(
            409,
            "MEMORY_NOT_PENDING_REVIEW",
            "Only a pending memory can be approved or rejected.",
        )
    now = datetime.now(UTC)
    if status == MemoryReviewStatus.APPROVED.value:
        # Approval makes this value authoritative for its key/scope. Any older
        # approved row is superseded rather than deleted, so the history stays.
        siblings = list(
            await db.scalars(
                select(AcademicMemory).where(
                    AcademicMemory.workspace_id == memory.workspace_id,
                    AcademicMemory.user_id == memory.user_id,
                    AcademicMemory.category == memory.category,
                    AcademicMemory.key == memory.key,
                    _scope_filter(
                        MemoryScope(memory.scope), memory.course_id, memory.assignment_id
                    ),
                    AcademicMemory.id != memory.id,
                    AcademicMemory.review_status == MemoryReviewStatus.APPROVED.value,
                )
            )
        )
        for sibling in siblings:
            sibling.review_status = MemoryReviewStatus.SUPERSEDED.value
            sibling.superseded_by_id = memory.id
            sibling.updated_at = now
        memory.review_status = MemoryReviewStatus.APPROVED.value
    else:
        memory.review_status = MemoryReviewStatus.REJECTED.value
    memory.reviewed_by_id = user.id
    memory.reviewed_at = now
    memory.updated_at = now
    await db.flush()
    await record_audit(
        db,
        user_id=user.id,
        workspace_id=memory.workspace_id,
        assignment_id=memory.assignment_id,
        event_type=AuditEventType.MEMORY_REVIEWED,
        entity_type="AcademicMemory",
        entity_id=memory.id,
        metadata={"review_status": memory.review_status},
    )
    return memory


async def delete_memory(
    db: AsyncSession, *, memory: AcademicMemory, user: User
) -> None:
    await record_audit(
        db,
        user_id=user.id,
        workspace_id=memory.workspace_id,
        assignment_id=memory.assignment_id,
        event_type=AuditEventType.MEMORY_DELETED,
        entity_type="AcademicMemory",
        entity_id=memory.id,
        metadata={"category": memory.category, "scope": memory.scope},
    )
    await db.delete(memory)


async def prune_expired(
    db: AsyncSession, *, workspace_id: UUID, user_id: UUID
) -> int:
    now = datetime.now(UTC)
    rows = list(
        await db.scalars(
            select(AcademicMemory).where(
                AcademicMemory.workspace_id == workspace_id,
                AcademicMemory.user_id == user_id,
                AcademicMemory.expires_at.is_not(None),
                AcademicMemory.expires_at <= now,
            )
        )
    )
    for row in rows:
        await db.delete(row)
    return len(rows)


async def memory_guidance(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    user_id: UUID,
    assignment_id: UUID | None = None,
    course_id: UUID | None = None,
    max_chars: int = 2_000,
) -> str | None:
    """Approved, non-sensitive memory as a bounded guidance block.

    Only approved entries are included. Sensitive entries are excluded from
    model context entirely, even when consent allowed storing them: storing a
    fact and sending it to a third-party provider are different decisions, and
    this method makes the narrower one.
    """
    now = datetime.now(UTC)
    conditions = [
        AcademicMemory.workspace_id == workspace_id,
        AcademicMemory.user_id == user_id,
        AcademicMemory.review_status == MemoryReviewStatus.APPROVED.value,
        AcademicMemory.sensitivity == "NORMAL",
        or_(AcademicMemory.expires_at.is_(None), AcademicMemory.expires_at > now),
        or_(
            AcademicMemory.course_id.is_(None),
            AcademicMemory.course_id == course_id,
        ),
        or_(
            AcademicMemory.assignment_id.is_(None),
            AcademicMemory.assignment_id == assignment_id,
        ),
    ]
    rows = list(
        await db.scalars(
            select(AcademicMemory)
            .where(*conditions)
            .order_by(AcademicMemory.created_at.desc())
            .limit(40)
        )
    )
    if not rows:
        return None
    lines: list[str] = []
    used = 0
    for row in rows:
        line = f"- [{row.category}] {row.key}: {row.value}"
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines) if lines else None
