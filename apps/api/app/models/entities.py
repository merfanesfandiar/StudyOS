from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.db.base import Base
from app.models.enums import (
    AcademicTaskPriority,
    AcademicTaskStatus,
    AcademicTaskType,
    AgentArtifactOwnership,
    AgentArtifactStatus,
    AgentArtifactType,
    AgentCheckpointStatus,
    AgentCheckpointType,
    AgentExecutionStatus,
    AgentExecutorKind,
    AgentInteractionPriority,
    AgentInteractionRisk,
    AgentInteractionStatus,
    AgentInteractionType,
    AgentRunMode,
    AgentRunStatus,
    AgentToolInvocationStatus,
    AIMode,
    AnalysisReviewStatus,
    AnalysisRunStatus,
    AssignmentStatus,
    ClassificationKind,
    ClassificationSource,
    ConstraintSeverity,
    ConstraintType,
    ConversationRole,
    ConversationStatus,
    DeliverableStatus,
    DeliverableType,
    DocumentIngestionStatus,
    EffortLevel,
    ExecutionArtifactKind,
    ExecutionAttemptStatus,
    ExecutionCleanupStatus,
    ExecutionJobStatus,
    ExecutionType,
    GuidanceLevel,
    MemoryReviewStatus,
    MemoryScope,
    MemorySensitivity,
    MemorySourceType,
    MessageKind,
    MLModelStatus,
    ModelTier,
    NotificationType,
    OutcomeStatus,
    PlanningRunStatus,
    PlanningStyle,
    PlanStatus,
    PlanTrigger,
    PredictionSource,
    QuestionStatus,
    RequirementPriority,
    RequirementStatus,
    RequirementType,
    RetrievalMode,
    SessionLength,
    TechnologyCategory,
    VerificationRunStatus,
    WorkspaceRole,
)
from app.models.identifiers import time_ordered_uuid


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class User(TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (Index("ix_users_email", "email", unique=True),)

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Bumped on logout. Tokens carry the version they were minted with, so an
    #: old but unexpired token stops authenticating as soon as this moves.
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    memberships: Mapped[list[WorkspaceMember]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    owned_workspaces: Mapped[Workspace] = relationship(
        back_populates="owner", cascade="all, delete-orphan"
    )
    notifications: Mapped[list[Notification]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    audit_logs: Mapped[list[AuditLog]] = relationship(back_populates="user")


class Workspace(TimestampMixin, Base):
    __tablename__ = "workspaces"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    #: ``RESTRICT``. A workspace is shareable via ``WorkspaceMember``, so cascading
    #: from ``owner_id`` meant deleting one member destroyed every course,
    #: assignment, analysis, plan, run and artifact belonging to everyone else.
    owner_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "users.id", name="fk_workspaces_owner_id_users", ondelete="RESTRICT"
        ),
        nullable=False,
        index=True,
    )

    owner: Mapped[User] = relationship(back_populates="owned_workspaces", foreign_keys=[owner_id])
    memberships: Mapped[list[WorkspaceMember]] = relationship(
        back_populates="workspace", cascade="all, delete-orphan"
    )
    courses: Mapped[list[Course]] = relationship(
        back_populates="workspace", cascade="all, delete-orphan"
    )
    assignments: Mapped[list[Assignment]] = relationship(
        back_populates="workspace", cascade="all, delete-orphan"
    )
    tags: Mapped[list[Tag]] = relationship(back_populates="workspace", cascade="all, delete-orphan")
    technologies: Mapped[list[Technology]] = relationship(
        back_populates="workspace", cascade="all, delete-orphan"
    )


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, default=WorkspaceRole.MEMBER.value
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    workspace: Mapped[Workspace] = relationship(back_populates="memberships")
    user: Mapped[User] = relationship(back_populates="memberships")


class Course(TimestampMixin, Base):
    __tablename__ = "courses"
    __table_args__ = (
        UniqueConstraint("workspace_id", "code", name="uq_courses_workspace_code"),
        Index("ix_courses_workspace_id", "workspace_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    workspace: Mapped[Workspace] = relationship(back_populates="courses")
    assignments: Mapped[list[Assignment]] = relationship(back_populates="course")


class Assignment(TimestampMixin, Base):
    __tablename__ = "assignments"
    __table_args__ = (
        Index("ix_assignments_workspace_id", "workspace_id"),
        Index("ix_assignments_course_id", "course_id"),
        Index("ix_assignments_deadline", "deadline"),
        Index("ix_assignments_workspace_status", "workspace_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    course_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("courses.id", ondelete="RESTRICT"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=AssignmentStatus.DRAFT.value, index=True
    )
    readiness_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ready_for_analysis_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Highest requirement number ever handed out. Kept on the row so a deleted
    #: REQ-004 is never handed to a different requirement, which would make old
    #: tasks, files and tests point at the wrong thing.
    requirement_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    workspace: Mapped[Workspace] = relationship(back_populates="assignments")
    course: Mapped[Course] = relationship(back_populates="assignments")
    requirements: Mapped[list[AssignmentRequirement]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="(AssignmentRequirement.position, AssignmentRequirement.sequence)",
    )
    constraints: Mapped[list[AssignmentConstraint]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="(AssignmentConstraint.position, AssignmentConstraint.created_at)",
    )
    criteria: Mapped[list[EvaluationCriterion]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="(EvaluationCriterion.position, EvaluationCriterion.created_at)",
    )
    deliverables: Mapped[list[Deliverable]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="(Deliverable.position, Deliverable.created_at)",
    )
    documents: Mapped[list[Document]] = relationship(
        back_populates="assignment", cascade="all, delete-orphan", order_by="Document.created_at"
    )
    technologies: Mapped[list[AssignmentTechnology]] = relationship(
        back_populates="assignment", cascade="all, delete-orphan"
    )
    tags: Mapped[list[AssignmentTag]] = relationship(
        back_populates="assignment", cascade="all, delete-orphan"
    )
    versions: Mapped[list[AssignmentVersion]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="AssignmentVersion.version",
    )
    analyses: Mapped[list[AssignmentAnalysis]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="AssignmentAnalysis.created_at",
    )
    analysis_runs: Mapped[list[AnalysisRun]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="AnalysisRun.started_at",
    )
    plans: Mapped[list[AcademicWorkPlan]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="AcademicWorkPlan.version",
    )
    planning_runs: Mapped[list[PlanningRun]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="PlanningRun.started_at",
    )
    agent_runs: Mapped[list[AgentRun]] = relationship(
        back_populates="assignment",
        cascade="all, delete-orphan",
        order_by="AgentRun.created_at",
    )


class AssignmentRequirement(TimestampMixin, Base):
    """One thing the finished work must accomplish.

    ``sequence`` is the stable, immutable identity behind the public
    ``REQ-001`` reference; it is assigned once and never reused, even after the
    requirement is deleted. ``position`` is the mutable display order.
    """

    __tablename__ = "assignment_requirements"
    __table_args__ = (
        UniqueConstraint("assignment_id", "sequence", name="uq_requirement_assignment_sequence"),
        Index("ix_assignment_requirements_assignment_id", "assignment_id"),
        Index("ix_assignment_requirements_status", "status"),
        Index("ix_assignment_requirements_priority", "priority"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[str] = mapped_column(
        String(20), nullable=False, default=RequirementPriority.MEDIUM.value
    )
    type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=RequirementType.OTHER.value
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=RequirementStatus.TODO.value
    )
    is_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    parent_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignment_requirements.id", name="fk_requirement_parent", ondelete="SET NULL"),
        nullable=True,
    )

    assignment: Mapped[Assignment] = relationship(back_populates="requirements")
    parent: Mapped[AssignmentRequirement | None] = relationship(
        back_populates="children", remote_side="AssignmentRequirement.id"
    )
    children: Mapped[list[AssignmentRequirement]] = relationship(back_populates="parent")
    dependencies: Mapped[list[RequirementDependency]] = relationship(
        back_populates="requirement",
        cascade="all, delete-orphan",
        foreign_keys="RequirementDependency.requirement_id",
    )
    dependents: Mapped[list[RequirementDependency]] = relationship(
        back_populates="depends_on",
        cascade="all, delete-orphan",
        foreign_keys="RequirementDependency.depends_on_id",
    )


class RequirementDependency(Base):
    """``requirement`` needs ``depends_on`` to exist first.

    A row means: "the requirement cannot start before its dependency is done".
    """

    __tablename__ = "requirement_dependencies"
    __table_args__ = (
        UniqueConstraint("requirement_id", "depends_on_id", name="uq_requirement_dependency_pair"),
        Index("ix_requirement_dependencies_requirement_id", "requirement_id"),
        Index("ix_requirement_dependencies_depends_on_id", "depends_on_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    requirement_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignment_requirements.id", ondelete="CASCADE"),
        nullable=False,
    )
    depends_on_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignment_requirements.id", ondelete="CASCADE"),
        nullable=False,
    )
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    assignment: Mapped[Assignment] = relationship()
    requirement: Mapped[AssignmentRequirement] = relationship(
        back_populates="dependencies", foreign_keys=[requirement_id]
    )
    depends_on: Mapped[AssignmentRequirement] = relationship(
        back_populates="dependents", foreign_keys=[depends_on_id]
    )


class AssignmentConstraint(TimestampMixin, Base):
    __tablename__ = "assignment_constraints"
    __table_args__ = (
        Index("ix_assignment_constraints_assignment_id", "assignment_id"),
        Index("ix_assignment_constraints_position", "position"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[str | None] = mapped_column(String(500), nullable=True)
    type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=ConstraintType.OTHER.value
    )
    severity: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ConstraintSeverity.WARNING.value
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    assignment: Mapped[Assignment] = relationship(back_populates="constraints")


class EvaluationCriterion(TimestampMixin, Base):
    __tablename__ = "evaluation_criteria"
    __table_args__ = (
        Index("ix_evaluation_criteria_assignment_id", "assignment_id"),
        Index("ix_evaluation_criteria_position", "position"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    weight: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    assignment: Mapped[Assignment] = relationship(back_populates="criteria")


class Deliverable(TimestampMixin, Base):
    """Something the student has to hand in."""

    __tablename__ = "deliverables"
    __table_args__ = (
        Index("ix_deliverables_assignment_id", "assignment_id"),
        Index("ix_deliverables_status", "status"),
        Index("ix_deliverables_position", "position"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=DeliverableType.DOCUMENT.value
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=DeliverableStatus.PENDING.value
    )
    is_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    assignment: Mapped[Assignment] = relationship(back_populates="deliverables")


class Technology(TimestampMixin, Base):
    """Workspace-scoped technology, reused across assignments.

    Deliberately not a global marketplace: technologies are normalised inside a
    workspace so assignment specifications stay portable without StudyOS owning a
    public technology database.
    """

    __tablename__ = "technologies"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "normalized_name", "version", name="uq_technology_workspace_identity"
        ),
        Index("ix_technologies_workspace_id", "workspace_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    category: Mapped[str] = mapped_column(
        String(30), nullable=False, default=TechnologyCategory.OTHER.value
    )

    workspace: Mapped[Workspace] = relationship(back_populates="technologies")
    assignments: Mapped[list[AssignmentTechnology]] = relationship(
        back_populates="technology", cascade="all, delete-orphan"
    )


class AssignmentTechnology(Base):
    __tablename__ = "assignment_technologies"
    __table_args__ = (
        UniqueConstraint("assignment_id", "technology_id", name="uq_assignment_technology"),
        Index("ix_assignment_technologies_assignment_id", "assignment_id"),
    )

    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True
    )
    technology_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("technologies.id", ondelete="CASCADE"), primary_key=True
    )

    assignment: Mapped[Assignment] = relationship(back_populates="technologies")
    technology: Mapped[Technology] = relationship(back_populates="assignments")


class Tag(TimestampMixin, Base):
    __tablename__ = "tags"
    __table_args__ = (
        UniqueConstraint("workspace_id", "normalized_name", name="uq_tag_workspace_name"),
        Index("ix_tags_workspace_id", "workspace_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(60), nullable=False)

    workspace: Mapped[Workspace] = relationship(back_populates="tags")
    assignments: Mapped[list[AssignmentTag]] = relationship(
        back_populates="tag", cascade="all, delete-orphan"
    )


class AssignmentTag(Base):
    __tablename__ = "assignment_tags"
    __table_args__ = (
        UniqueConstraint("assignment_id", "tag_id", name="uq_assignment_tag"),
        Index("ix_assignment_tags_assignment_id", "assignment_id"),
        Index("ix_assignment_tags_tag_id", "tag_id"),
    )

    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True
    )
    tag_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    )

    assignment: Mapped[Assignment] = relationship(back_populates="tags")
    tag: Mapped[Tag] = relationship(back_populates="assignments")


class AssignmentVersion(Base):
    """Immutable point-in-time snapshot of one specification state.

    The relational tables remain the source of truth. This is an audit trail:
    rows are never mutated and are only read to show history or to diff what
    changed, so storing the snapshot as JSON is deliberate.
    """

    __tablename__ = "assignment_versions"
    __table_args__ = (
        UniqueConstraint("assignment_id", "version", name="uq_assignment_version"),
        Index("ix_assignment_versions_assignment_id", "assignment_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    change_summary: Mapped[str] = mapped_column(String(500), nullable=False)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    assignment: Mapped[Assignment] = relationship(back_populates="versions")
    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("storage_key", name="uq_documents_storage_key"),
        Index("ix_documents_assignment_id", "assignment_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    assignment: Mapped[Assignment] = relationship(back_populates="documents")


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_user_id_created_at", "user_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=NotificationType.INFO.value
    )
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    user: Mapped[User] = relationship(back_populates="notifications")


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_user_id_created_at", "user_id", "created_at"),
        Index("ix_audit_logs_workspace_id_created_at", "workspace_id", "created_at"),
        Index("ix_audit_logs_assignment_id", "assignment_id"),
        Index("ix_audit_logs_agent_run_id", "agent_run_id"),
        Index("ix_audit_logs_event_type", "event_type"),
        Index("ix_audit_logs_entity", "entity_type", "entity_id"),
        Index("ix_audit_logs_created_at", "created_at"),
    )

    # A time-ordered id keeps the assignment activity feed stable: several audit
    # rows can share one timestamp, and a random uuid would reshuffle the page.
    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    user_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    workspace_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="SET NULL"), nullable=True
    )
    assignment_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignments.id", name="fk_audit_logs_assignment_id", ondelete="SET NULL"),
        nullable=True,
    )
    agent_run_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    action: Mapped[str | None] = mapped_column(String(80), nullable=True)
    target_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    target_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False, default="user")
    outcome: Mapped[str | None] = mapped_column(String(30), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    policy_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    user: Mapped[User | None] = relationship(back_populates="audit_logs")


# ---------------------------------------------------------------------------
# Phase 3: universal academic assignment intelligence
#
# An analysis is an *AI interpretation*, never authoritative data. It is stored
# as one immutable JSON snapshot plus a small set of mutable review fields, so a
# student can accept, reject, edit or answer questions without the model ever
# rewriting the assignment's requirements, deadline, rubric or constraints.
# ---------------------------------------------------------------------------


class AssignmentAnalysis(TimestampMixin, Base):
    __tablename__ = "assignment_analyses"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "idempotency_key", name="uq_analysis_assignment_idempotency"
        ),
        Index("ix_assignment_analyses_assignment_id", "assignment_id"),
        Index(
            "ix_assignment_analyses_assignment_stale",
            "assignment_id",
            "is_stale",
        ),
        Index(
            "ix_assignment_analyses_assignment_revision",
            "assignment_id",
            "revision",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    #: Schema/contract version of the assigned analysis, bumped when the shape of
    #: the payload changes incompatibly.
    analysis_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: Monotonic per-assignment counter, 1 for the first analysis. ``created_at`` is
    #: not unique enough to order by: the database clock has one-second resolution on
    #: SQLite, so two analyses in the same second tie and "newest" becomes arbitrary.
    #: This is the authoritative ordering for "the latest analysis".
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: The immutable specification version this analysis was computed against.
    specification_version: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Stable hash of the analyzer input, so the same input can be recognised.
    specification_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Deterministic key over assignment + spec + prompt + provider + model.
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    model: Mapped[str] = mapped_column(String(160), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AnalysisReviewStatus.PENDING.value, index=True
    )
    #: The validated AI analysis. Immutable: never overwritten by a user edit.
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    #: Human corrections layered on top. ``None`` means the student has not
    #: changed anything. Authoritative assignment data is never touched here.
    edited_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    is_stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    stale_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    assignment: Mapped[Assignment] = relationship(back_populates="analyses")
    reviewed_by: Mapped[User | None] = relationship(foreign_keys=[reviewed_by_id])
    #: Not ``delete-orphan``: the foreign key is ``ON DELETE SET NULL`` and an ORM
    #: delete cascade silently overrides it. Run history must outlive the analysis
    #: that produced it - ``assignment_id`` is ``CASCADE``, so deleting the whole
    #: assignment still removes the runs.
    runs: Mapped[list[AnalysisRun]] = relationship(
        back_populates="analysis"
    )
    questions: Mapped[list[AnalysisQuestion]] = relationship(
        back_populates="analysis",
        cascade="all, delete-orphan",
        order_by="(AnalysisQuestion.position, AnalysisQuestion.created_at)",
    )
    classifications: Mapped[list[AnalysisClassification]] = relationship(
        back_populates="analysis",
        cascade="all, delete-orphan",
        order_by="(AnalysisClassification.kind, AnalysisClassification.position)",
    )


class AnalysisRun(TimestampMixin, Base):
    """One execution of the analyzer. Telemetry only, never chain-of-thought."""

    __tablename__ = "analysis_runs"
    __table_args__ = (
        Index("ix_analysis_runs_assignment_id", "assignment_id"),
        Index("ix_analysis_runs_status", "status"),
        Index("ix_analysis_runs_assignment_started", "assignment_id", "started_at"),
        Index("uq_analysis_runs_idempotency_key", "idempotency_key", unique=True),
    )

    #: Time-ordered so the run list is stable when several runs share a second.
    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    analysis_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignment_analyses.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AnalysisRunStatus.QUEUED.value
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    model: Mapped[str] = mapped_column(String(160), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    specification_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    output_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    token_usage: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    estimated_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    triggered_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    assignment: Mapped[Assignment] = relationship(back_populates="analysis_runs")
    analysis: Mapped[AssignmentAnalysis | None] = relationship(back_populates="runs")
    triggered_by: Mapped[User | None] = relationship(foreign_keys=[triggered_by_id])


class AnalysisQuestion(TimestampMixin, Base):
    """A clarification question the student can ask their instructor."""

    __tablename__ = "analysis_questions"
    __table_args__ = (
        UniqueConstraint("analysis_id", "code", name="uq_analysis_question_code"),
        Index("ix_analysis_questions_analysis_id", "analysis_id"),
        Index("ix_analysis_questions_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    analysis_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignment_analyses.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Stable ``Q-001`` reference within one analysis.
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    priority: Mapped[str] = mapped_column(String(20), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=QuestionStatus.OPEN.value
    )
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    answered_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    analysis: Mapped[AssignmentAnalysis] = relationship(back_populates="questions")
    answered_by: Mapped[User | None] = relationship(foreign_keys=[answered_by_id])


class AnalysisClassification(TimestampMixin, Base):
    """One classified assignment type or academic domain, AI- or user-assigned.

    A user correction is stored as a new ``USER`` row and the AI's ``AI`` rows
    remain, so a classification can always be audited rather than silently
    overwritten.
    """

    __tablename__ = "analysis_classifications"
    __table_args__ = (
        UniqueConstraint(
            "analysis_id", "kind", "value", "source", name="uq_analysis_classification"
        ),
        Index("ix_analysis_classifications_analysis_id", "analysis_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    analysis_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignment_analyses.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ClassificationKind.TYPE.value
    )
    value: Mapped[str] = mapped_column(String(40), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    source: Mapped[str] = mapped_column(
        String(10), nullable=False, default=ClassificationSource.AI.value
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    analysis: Mapped[AssignmentAnalysis] = relationship(back_populates="classifications")


# ---------------------------------------------------------------------------
# Phase 4: the Academic Planning Engine.
#
# A plan is a versioned, human-approved projection of an analysis into ordered
# academic tasks. Three rules shaped these tables:
#
# 1. Plans are immutable versions. Editing a plan creates the next version rather
#    than mutating the approved one, so "what the student approved" stays
#    answerable after they change their mind.
# 2. Task-to-requirement links are rows, not embedded JSON, because traceability
#    is the feature that makes a plan trustworthy and it has to be queryable and
#    enforceable.
# 3. Task dependencies are rows rather than an array so cycle detection can run
#    in SQL and in the validator without re-parsing a blob.
# ---------------------------------------------------------------------------


class AcademicWorkPlan(TimestampMixin, Base):
    """A versioned, reviewable plan of academic work for one assignment."""

    __tablename__ = "academic_work_plans"
    __table_args__ = (
        UniqueConstraint("assignment_id", "version", name="uq_work_plan_assignment_version"),
        Index("ix_academic_work_plans_assignment_id", "assignment_id"),
        Index("ix_academic_work_plans_analysis_id", "analysis_id"),
        Index(
            "ix_academic_work_plans_assignment_status",
            "assignment_id",
            "status",
        ),
        Index("ix_academic_work_plans_plan_status", "status"),
        Index(
            "ix_academic_work_plans_source_verification_run_id",
            "source_verification_run_id",
        ),
        CheckConstraint(
            "status IN ('DRAFT','GENERATING','READY_FOR_REVIEW','APPROVED',"
            "'IN_PROGRESS','COMPLETED','ARCHIVED','STALE')",
            name="status_valid",
        ),
        Index(
            "uq_academic_work_plans_idempotency_key",
            "idempotency_key",
            unique=True,
            sqlite_where=sqlalchemy.text("idempotency_key IS NOT NULL"),
            postgresql_where=sqlalchemy.text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    #: The analysis this plan was generated from. The FK is SET NULL rather than
    #: CASCADE on purpose: deleting an analysis must not silently delete approved
    #: student work. The plan survives and reports itself as orphaned instead.
    analysis_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignment_analyses.id", ondelete="SET NULL"),
        nullable=True,
    )
    #: Monotonic per-assignment version, 1 for the first plan. A plan is never
    #: updated in place across versions; this is the authoritative ordering.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: Why this version exists. Shown to the student so a regeneration is legible
    #: rather than surprising.
    reason: Mapped[str] = mapped_column(
        String(200), nullable=False, default=PlanTrigger.GENERATED.value
    )
    trigger: Mapped[str] = mapped_column(
        String(20), nullable=False, default=PlanTrigger.GENERATED.value
    )
    #: Sections the model changed relative to the previous version, as plan-relative
    #: keys such as ``tasks:3`` or ``milestones``. ``None`` means a first version.
    changed_sections: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=PlanStatus.DRAFT.value)
    objectives: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    #: The validated plan payload: tasks, milestones, verification points, effort
    #: and risk. Kept as JSON for the same reason the analysis payload is: it is a
    #: document the model produced, it is versioned wholesale, and the queryable
    #: projections below are what the database must enforce.
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    estimated_effort: Mapped[str] = mapped_column(
        String(20), nullable=False, default=EffortLevel.UNKNOWN.value
    )
    min_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Set when the source analysis moved on. A stale plan stays readable but
    #: cannot be approved or treated as current.
    is_stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    stale_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: Deterministic key over assignment + analysis + planner prompt + model, so a
    #: repeated identical request does not bill twice.
    #: The *client-supplied* request key, unique per assignment. This is the
    #: deduplication target, so it is the one column that has to be
    #: constrained. Regeneration is a legitimate repeat of identical input, so
    #: constraining the input fingerprint instead would forbid it outright.
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: Deterministic hash of everything that shapes the output, kept for
    #: observability ('did the prompt change between versions?') and
    #: deliberately not unique.
    input_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The verification run this version was planned from, when it closed a
    #: learning loop. ``SET NULL`` because deleting a verification history must
    #: not delete the student's plan; the plan simply stops claiming a source.
    source_verification_run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        # Explicit short name: the naming convention would produce an
        # identifier longer than PostgreSQL's 63-character limit.
        ForeignKey(
            "verification_runs.id",
            ondelete="SET NULL",
            name="fk_academic_work_plans_source_verification_run",
        ),
        nullable=True,
    )

    assignment: Mapped[Assignment] = relationship(back_populates="plans")
    analysis: Mapped[AssignmentAnalysis | None] = relationship(foreign_keys=[analysis_id])
    approved_by: Mapped[User | None] = relationship(foreign_keys=[approved_by_id])
    tasks: Mapped[list[PlanTask]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="(PlanTask.position, PlanTask.created_at)",
    )
    task_requirements: Mapped[list[PlanTaskRequirement]] = relationship(
        back_populates="plan", cascade="all, delete-orphan"
    )
    task_deliverables: Mapped[list[PlanTaskDeliverable]] = relationship(
        back_populates="plan", cascade="all, delete-orphan"
    )
    dependencies: Mapped[list[PlanTaskDependency]] = relationship(
        back_populates="plan", cascade="all, delete-orphan"
    )
    milestones: Mapped[list[PlanMilestone]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        order_by="(PlanMilestone.position, PlanMilestone.created_at)",
    )
    #: Not ``delete-orphan`` on either: ``plan_id`` is ``ON DELETE SET NULL`` so run
    #: history outlives the plan it was scheduled from, and an ORM delete cascade
    #: silently overrides that. ``assignment_id`` is ``CASCADE`` - deleting the
    #: assignment still removes the runs, which is the ownership that matters.
    runs: Mapped[list[PlanningRun]] = relationship(
        back_populates="plan"
    )
    agent_runs: Mapped[list[AgentRun]] = relationship(
        back_populates="plan"
    )


class PlanTask(Base):
    """One unit of academic work. Generic by design: no task assumes code."""

    __tablename__ = "plan_tasks"
    __table_args__ = (
        UniqueConstraint("plan_id", "key", name="uq_plan_task_plan_key"),
        Index("ix_plan_tasks_plan_id", "plan_id"),
        Index("ix_plan_tasks_plan_status", "plan_id", "status"),
        Index("ix_plan_tasks_type", "type"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    plan_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("academic_work_plans.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Stable plan-local key (``T1``, ``T2``). Unlike the database id this is what
    #: the model emits and what dependency edges reference, so it must survive a
    #: regeneration that preserves unrelated tasks.
    key: Mapped[str] = mapped_column(String(20), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=AcademicTaskType.OTHER.value
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AcademicTaskStatus.PENDING.value
    )
    priority: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AcademicTaskPriority.MEDIUM.value
    )
    #: Topological order within the plan. Renumbered on reorder so it always
    #: reflects the current graph rather than the original generation order.
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    estimated_effort: Mapped[str] = mapped_column(
        String(20), nullable=False, default=EffortLevel.UNKNOWN.value
    )
    min_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    verification_method: Mapped[str | None] = mapped_column(String(300), nullable=True)
    acceptance_criteria: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    resources: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: True when the student added or edited this task. Regeneration preserves
    #: user-authored tasks and must never overwrite them.
    is_user_authored: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    plan: Mapped[AcademicWorkPlan] = relationship(back_populates="tasks")
    requirement_links: Mapped[list[PlanTaskRequirement]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )
    deliverable_links: Mapped[list[PlanTaskDeliverable]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )
    predecessors: Mapped[list[PlanTaskDependency]] = relationship(
        back_populates="successor",
        cascade="all, delete-orphan",
        foreign_keys="PlanTaskDependency.successor_id",
    )
    successors: Mapped[list[PlanTaskDependency]] = relationship(
        back_populates="predecessor",
        cascade="all, delete-orphan",
        foreign_keys="PlanTaskDependency.predecessor_id",
    )
    #: Deliberately **not** ``cascade="all, delete-orphan"``.
    #:
    #: An ORM delete cascade is issued as explicit ``DELETE`` statements by the
    #: unit of work and silently overrides whatever the foreign key says. This one
    #: therefore defeated ``ON DELETE SET NULL`` completely: ``0007`` set the
    #: action and wrote the rationale for preserving attempt history, and then
    #: every ``session.delete(task)`` deleted that history anyway. The column
    #: action is the one that should decide, so nothing here may cascade a delete.
    #:
    #: The row survives with ``task_id`` cleared; ``task_key`` keeps it
    #: attributable without the task it was recorded for.
    agent_executions: Mapped[list[AgentTaskExecution]] = relationship(
        back_populates="task"
    )


class PlanTaskRequirement(Base):
    """Traceability edge: this task exists because of this requirement.

    The requirement key is stored as text rather than a foreign key on purpose.
    A requirement key is a planning-contract-local reference (``R3``), not a
    database id, and the same key can be a normalised requirement or a work area
    reference. The FK that matters is to the plan: dropping a plan drops its
    traceability, and dropping an analysis does not.
    """

    __tablename__ = "plan_task_requirements"
    __table_args__ = (
        UniqueConstraint("task_id", "requirement_key", name="uq_plan_task_requirement"),
        Index("ix_plan_task_requirements_plan_id", "plan_id"),
        Index("ix_plan_task_requirements_task_id", "task_id"),
        Index("ix_plan_task_requirements_key", "plan_id", "requirement_key"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    plan_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("academic_work_plans.id", ondelete="CASCADE"),
        nullable=False,
    )
    task_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("plan_tasks.id", ondelete="CASCADE"), nullable=False
    )
    requirement_key: Mapped[str] = mapped_column(String(40), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    plan: Mapped[AcademicWorkPlan] = relationship(back_populates="task_requirements")
    task: Mapped[PlanTask] = relationship(back_populates="requirement_links")


class PlanTaskDeliverable(Base):
    """Traceability edge: this task contributes to this deliverable."""

    __tablename__ = "plan_task_deliverables"
    __table_args__ = (
        UniqueConstraint("task_id", "deliverable_key", name="uq_plan_task_deliverable"),
        Index("ix_plan_task_deliverables_plan_id", "plan_id"),
        Index("ix_plan_task_deliverables_task_id", "task_id"),
        Index("ix_plan_task_deliverables_key", "plan_id", "deliverable_key"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    plan_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("academic_work_plans.id", ondelete="CASCADE"),
        nullable=False,
    )
    task_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("plan_tasks.id", ondelete="CASCADE"), nullable=False
    )
    deliverable_key: Mapped[str] = mapped_column(String(40), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    plan: Mapped[AcademicWorkPlan] = relationship(back_populates="task_deliverables")
    task: Mapped[PlanTask] = relationship(back_populates="deliverable_links")


class PlanTaskDependency(Base):
    """A directed edge ``predecessor -> successor`` in the task graph.

    Self-references are named explicitly so Alembic can round-trip them. The
    database cannot prevent a cycle across rows, so the deterministic validator
    in ``app/modules/planning/graph.py`` is the authority on that; the service
    refuses to persist a plan that has not passed it.
    """

    __tablename__ = "plan_task_dependencies"
    __table_args__ = (
        UniqueConstraint("predecessor_id", "successor_id", name="uq_plan_task_dependency"),
        Index("ix_plan_task_dependencies_plan_id", "plan_id"),
        Index("ix_plan_task_dependencies_predecessor", "predecessor_id"),
        Index("ix_plan_task_dependencies_successor", "successor_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    plan_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("academic_work_plans.id", ondelete="CASCADE"),
        nullable=False,
    )
    predecessor_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plan_tasks.id", ondelete="CASCADE", name="fk_plan_dependency_predecessor"),
        nullable=False,
    )
    successor_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plan_tasks.id", ondelete="CASCADE", name="fk_plan_dependency_successor"),
        nullable=False,
    )
    #: Why this ordering exists, shown to the student when they ask "why is this
    #: here first?".
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    plan: Mapped[AcademicWorkPlan] = relationship(back_populates="dependencies")
    predecessor: Mapped[PlanTask] = relationship(
        back_populates="successors", foreign_keys=[predecessor_id]
    )
    successor: Mapped[PlanTask] = relationship(
        back_populates="predecessors", foreign_keys=[successor_id]
    )


class PlanMilestone(Base):
    """A meaningful checkpoint in the plan.

    Deliberately few. A plan with thirty milestones has none, so the planner caps
    them and the UI treats them as progress markers rather than tasks.
    """

    __tablename__ = "plan_milestones"
    __table_args__ = (
        UniqueConstraint("plan_id", "key", name="uq_plan_milestone_plan_key"),
        Index("ix_plan_milestones_plan_id", "plan_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    plan_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("academic_work_plans.id", ondelete="CASCADE"),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(String(20), nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AcademicTaskStatus.PENDING.value
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    plan: Mapped[AcademicWorkPlan] = relationship(back_populates="milestones")


class PlanningRun(TimestampMixin, Base):
    """One execution of the planner. Telemetry only, never chain-of-thought.

    Mirrors ``AnalysisRun`` so both AI subsystems answer the same operational
    questions: which model ran, on what, for how long, at what cost, and what
    went wrong. ``routing_reason`` is a one-line explanation written for a human,
    not the router's internal scoring.
    """

    __tablename__ = "planning_runs"
    __table_args__ = (
        Index("ix_planning_runs_assignment_id", "assignment_id"),
        Index("ix_planning_runs_plan_id", "plan_id"),
        Index("ix_planning_runs_status", "status"),
        Index("ix_planning_runs_assignment_started", "assignment_id", "started_at"),
        Index(
            "uq_planning_runs_idempotency_key",
            "idempotency_key",
            unique=True,
            sqlite_where=sqlalchemy.text("idempotency_key IS NOT NULL"),
            postgresql_where=sqlalchemy.text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    plan_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("academic_work_plans.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=PlanningRunStatus.QUEUED.value
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    model: Mapped[str] = mapped_column(String(160), nullable=False)
    model_tier: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ModelTier.EFFICIENT.value
    )
    #: Concise, human-readable selection explanation. Never internal reasoning.
    routing_reason: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    routing_confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    complexity: Mapped[str] = mapped_column(String(20), nullable=False, default="MEDIUM")
    #: Set when this run fell back from the advanced tier to the efficient one.
    fell_back_from_tier: Mapped[str | None] = mapped_column(String(20), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    analysis_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Client-supplied request key, when the caller supplied one. Nullable
    #: because a plain regeneration is *not* a duplicate request; the
    #: reasoning is recorded once on ``AcademicWorkPlan.idempotency_key``.
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    input_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    output_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: A planning run is created already RUNNING (the row is the evidence that
    #: generation was attempted), so this is part of the contract, not optional
    #: telemetry. Migration 0016 backfills any historical null with created_at.
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    token_usage: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    estimated_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    triggered_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    plan: Mapped[AcademicWorkPlan | None] = relationship(back_populates="runs")
    assignment: Mapped[Assignment] = relationship(back_populates="planning_runs")
    triggered_by: Mapped[User | None] = relationship(foreign_keys=[triggered_by_id])


class PlanningPreference(Base):
    """Per-workspace planning and AI preferences.

    Workspace-scoped rather than user-scoped on purpose: a future shared workspace
    should plan consistently for everyone in it, and per-user duplication would
    make two members of the same course see different plans for the same brief.
    """

    __tablename__ = "planning_preferences"
    __table_args__ = (Index("ix_planning_preferences_workspace_id", "workspace_id"),)

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        primary_key=True,
    )
    planning_style: Mapped[str] = mapped_column(
        String(20), nullable=False, default=PlanningStyle.BALANCED.value
    )
    guidance_level: Mapped[str] = mapped_column(
        String(20), nullable=False, default=GuidanceLevel.MEDIUM.value
    )
    session_length: Mapped[str] = mapped_column(
        String(20), nullable=False, default=SessionLength.MEDIUM.value
    )
    ai_mode: Mapped[str] = mapped_column(String(20), nullable=False, default=AIMode.AUTO.value)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


# ---------------------------------------------------------------------------
# Phase 5: the Professional Agent Runtime.
#
# An agent run is a durable, resumable attempt to execute an approved plan. The
# runtime is deliberately incapable of unrestricted action: it has no shell, no
# browser, no outbound network and no filesystem access. What it does have is a
# complete record of what it tried, why, at what cost, and what it produced — so
# a run is auditable and restartable rather than a black box that either worked
# or did not.
#
# The tables split along three seams:
#
#   * ``agent_runs`` is the lifecycle and the only place limits are enforced.
#   * ``agent_task_executions`` is the per-attempt ledger, so a retried task
#     keeps every failed attempt instead of overwriting the last one.
#   * ``agent_events`` is the user-facing activity stream, deliberately separate
#     from ``agent_decisions`` which holds the structured rationale.
#
# Nothing here stores chain-of-thought. Decisions record an action, a reason and
# an outcome, which is what an auditor actually needs.
# ---------------------------------------------------------------------------


class AgentRun(TimestampMixin, Base):
    """One attempt to execute an approved plan.

    A run references the exact plan version it was started against. If the plan is
    later regenerated the run stays bound to the version it is working on, because
    "this task completed" is only meaningful relative to what the task said at the
    time.
    """

    __tablename__ = "agent_runs"
    __table_args__ = (
        Index("ix_agent_runs_assignment_id", "assignment_id"),
        Index("ix_agent_runs_plan_id", "plan_id"),
        Index("ix_agent_runs_status", "status"),
        Index("ix_agent_runs_assignment_status", "assignment_id", "status"),
        CheckConstraint(
            "status IN ('CREATED','STARTING','RUNNING','WAITING_FOR_USER','PAUSED',"
            "'BLOCKED','COMPLETED','FAILED','CANCELLED')",
            name="status_valid",
        ),
        Index(
            "uq_agent_runs_idempotency_key",
            "idempotency_key",
            unique=True,
            sqlite_where=sqlalchemy.text("idempotency_key IS NOT NULL"),
            postgresql_where=sqlalchemy.text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    #: SET NULL, not CASCADE: deleting a plan must not delete the record of work
    #: a student already did against it.
    plan_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("academic_work_plans.id", ondelete="SET NULL"),
        nullable=True,
    )
    #: Frozen at creation. Used to detect that the underlying plan was regenerated
    #: mid-run without re-reading the plan.
    plan_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentRunStatus.CREATED.value
    )
    mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentRunMode.SUPERVISED.value
    )
    #: Set once the run stops for a checkpoint or a wall, and cleared on resume.
    #: A run with no reason is indistinguishable from one that is merely slow.
    paused_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    #: Which model served the most recent step, kept denormalised so the run
    #: summary is one row read rather than a join over executions.
    model: Mapped[str | None] = mapped_column(String(160), nullable=True)
    model_tier: Mapped[str | None] = mapped_column(String(20), nullable=True)
    routing_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    #: Hard loop budget. Exceeding it fails the run with SYSTEM_ERROR rather than
    #: looping forever; see ``AgentLimits``.
    iteration_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_iterations: Mapped[int] = mapped_column(Integer, nullable=False, default=40)
    max_cost: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, default=Decimal("5.000000")
    )
    #: Remaining budgets, snapshotted onto the run alongside ``max_iterations``
    #: and ``max_cost``. The iteration bound alone does not bound spend: forty
    #: permitted steps of five thousand tokens each is not a bounded run, so the
    #: token ceilings have to be part of what a run was promised at creation.
    #: Stored rather than read from settings because a resumed run must keep the
    #: rules it started under, and a config reload must not move the ceiling under
    #: a run that is already partway through.
    max_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=400_000)
    max_output_tokens_per_step: Mapped[int] = mapped_column(
        Integer, nullable=False, default=4_000
    )
    max_input_tokens_per_step: Mapped[int] = mapped_column(
        Integer, nullable=False, default=32_000
    )
    #: Accumulated estimate. Compared against ``max_cost`` before each provider
    #: call, so a runaway loop is stopped rather than discovered on the invoice.
    estimated_cost: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, default=Decimal("0.000000")
    )
    token_usage: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    #: Deterministic key over assignment + plan version + request, so a double
    #: click does not start two runs.
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: Monotonic counter bumped inside the run lock before every step. A step that
    #: finds its write lost means it was superseded by a concurrent writer.
    lock_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Set while a step is in flight. A run left RUNNING with a stale heartbeat
    #: after a restart is what ``AgentRecoveryService`` looks for.
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    triggered_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    assignment: Mapped[Assignment] = relationship(back_populates="agent_runs")
    plan: Mapped[AcademicWorkPlan | None] = relationship(back_populates="agent_runs")
    triggered_by: Mapped[User | None] = relationship(foreign_keys=[triggered_by_id])
    executions: Mapped[list[AgentTaskExecution]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="AgentTaskExecution.attempt"
    )
    artifacts: Mapped[list[AgentArtifact]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    checkpoints: Mapped[list[AgentCheckpoint]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    interactions: Mapped[list[AgentInteraction]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    interaction_responses: Mapped[list[AgentInteractionResponse]] = relationship()
    events: Mapped[list[AgentEvent]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    decisions: Mapped[list[AgentDecision]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    tool_invocations: Mapped[list[AgentToolInvocation]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class AgentTaskExecution(Base):
    """One attempt at one plan task.

    A retried task gains a new row rather than being updated in place. Losing the
    earlier attempts would lose the only evidence of *how* the work failed, which
    is what makes the failure category and backoff policy meaningful over time.
    """

    __tablename__ = "agent_task_executions"
    __table_args__ = (
        UniqueConstraint("run_id", "task_id", "attempt", name="uq_agent_execution_attempt"),
        Index("ix_agent_task_executions_run_id", "run_id"),
        Index("ix_agent_task_executions_task_id", "task_id"),
        Index("ix_agent_task_executions_status", "status"),
        CheckConstraint(
            "status IN ('SUCCESS', 'PARTIAL_SUCCESS', 'FAILED', 'BLOCKED', "
            "'NEEDS_USER_INPUT', 'NEEDS_APPROVAL', 'SKIPPED')",
            name="status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    #: ``SET NULL``, not ``CASCADE``. The class docstring explains why the attempt
    #: history must outlive the task, and three sibling columns already do this.
    #: Nullable because ``SET NULL`` and ``NOT NULL`` cannot both hold: against a
    #: non-nullable column the action makes the delete *fail* rather than preserve
    #: the row, so the column meant to guarantee the history was the one
    #: guaranteeing the task could never be deleted. Every attempt is still
    #: written with a ``task_id`` while its task exists; only a deletion clears it,
    #: and ``task_key`` below keeps the row attributable.
    task_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plan_tasks.id", name="fk_agent_execution_task", ondelete="SET NULL"),
        nullable=True,
    )
    #: Plan-local key copied at execution time so the row is readable after the
    #: task row changes and self-describing in the activity feed.
    task_key: Mapped[str] = mapped_column(String(20), nullable=False)
    #: 1-based. Attempt 1 is the first try; a retry is attempt 2, and so on.
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=AgentExecutionStatus.FAILED.value
    )
    executor: Mapped[str] = mapped_column(
        String(30), nullable=False, default=AgentExecutorKind.REASONING.value
    )
    #: The specialized academic worker that served this attempt, e.g. ``MATHEMATICS``
    #: for a proof task. ``None`` for rows written before Phase 6. Kept alongside
    #: ``executor`` because the two answer different questions: the executor says
    #: *how* the work was carried out, the worker says *which tool boundary* served it.
    worker: Mapped[str | None] = mapped_column(String(30), nullable=True)
    model: Mapped[str | None] = mapped_column(String(160), nullable=True)
    model_tier: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: What the executor produced. ``None`` for a failure that produced nothing.
    output: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    #: User-safe structured rationale. Never raw model reasoning.
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_usage: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    estimated_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    failure_category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Recorded so the retry policy can back off based on elapsed time rather than
    #: on a wall-clock guess.
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Rejected-by-validation detail when the model output failed the decision
    #: contract. Kept apart from ``error_message`` so a schema failure is
    #: distinguishable from an execution failure.
    validation_errors: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    run: Mapped[AgentRun] = relationship(back_populates="executions")
    task: Mapped[PlanTask] = relationship(back_populates="agent_executions")


class AgentToolInvocation(Base):
    """One recorded tool call, whatever its outcome.

    Every ``CALL_TOOL`` the runtime dispatches is recorded here, including calls
    the runtime blocked. That is deliberate: the run's observability is what makes
    "why did this step fail" answerable from the log alone, and a blocked call is
    exactly the kind of event a review wants to count.

    ``task_id`` uses ``SET NULL`` like the sibling agent tables: the invocation
    history must outlive the task it was recorded for, and ``task_key`` keeps the
    row attributable after a task deletion.
    """

    __tablename__ = "agent_tool_invocations"
    __table_args__ = (
        Index("ix_agent_tool_invocations_run_id", "run_id"),
        Index("ix_agent_tool_invocations_run_status", "run_id", "status"),
        Index("ix_agent_tool_invocations_run_tool", "run_id", "tool_name"),
        Index("ix_agent_tool_invocations_tool", "tool_name"),
        CheckConstraint(
            "status IN ('SUCCESS', 'FAILED', 'BLOCKED')",
            name="status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plan_tasks.id", name="fk_agent_tool_invocation_task", ondelete="SET NULL"),
        nullable=True,
    )
    #: Plan-local key copied at call time, so the row survives a task deletion and
    #: reads as self-describing in the invocation log.
    task_key: Mapped[str] = mapped_column(String(20), nullable=False)
    #: Which specialized worker authorised this call. Mirrors
    #: ``AgentTaskExecution.worker``; stored here too so the log does not need the
    #: execution row to say who served the call.
    worker_kind: Mapped[str | None] = mapped_column(String(30), nullable=True)
    #: The registered tool id as the decision named it, e.g. ``calculate``.
    tool_name: Mapped[str] = mapped_column(String(60), nullable=False)
    #: The runtime iteration that spent this call.
    iteration: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentToolInvocationStatus.BLOCKED.value
    )
    args: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: A bounded snapshot of what the tool returned. String fields are truncated at
    #: write time so the log stays small; the full artifact lives on the run.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    run: Mapped[AgentRun] = relationship(back_populates="tool_invocations")
    task: Mapped[PlanTask | None] = relationship(foreign_keys=[task_id])


class AgentArtifact(TimestampMixin, Base):
    """Something the run produced, owned by the student and versioned by revision.

    ``code`` is a permitted artifact type, but it is stored as text and never
    executed by the runtime. That is the whole boundary in one column.
    """

    __tablename__ = "agent_artifacts"
    __table_args__ = (
        UniqueConstraint("run_id", "task_id", "revision", name="uq_agent_artifact_revision"),
        Index("ix_agent_artifacts_run_id", "run_id"),
        Index("ix_agent_artifacts_run_type", "run_id", "artifact_type"),
        Index("ix_agent_artifacts_worker_name", "worker_name"),
        CheckConstraint(
            "status IN ('DRAFT','ACTIVE','SUPERSEDED','ARCHIVED')",
            name="status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plan_tasks.id", name="fk_agent_artifact_task", ondelete="SET NULL"),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    artifact_type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=AgentArtifactType.TEXT.value
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentArtifactStatus.DRAFT.value
    )
    #: Who the artifact belongs to. ``USER_OWNED`` marks student work the runtime
    #: must never mutate in place: a change is written as a new revision instead,
    #: so an agent can build on a student's draft without overwriting it.
    ownership: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentArtifactOwnership.AGENT_OWNED.value
    )
    #: The body. For MARKDOWN this is the rendered source; for CODE it is text
    #: that is never run.
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: Structured companion to ``content`` for results that have one: a
    #: calculation's intermediate values, a solution's steps.
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    #: Which worker produced this, e.g. ``core`` or ``math_solver``. ``None`` means
    #: the core runtime wrote it directly. This is the column that makes a
    #: specialised worker's output attributable, reviewable and excluded by name.
    worker_name: Mapped[str | None] = mapped_column(String(60), nullable=True)
    #: 1-based revision counter. An update supersedes rather than overwrites, so
    #: "what the run produced, then what the student asked for" stays answerable.
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: Free-text link to the assignment deliverable this satisfies, if any. A
    #: string, not a foreign key: the agent must not claim a deliverable is done.
    deliverable_key: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    run: Mapped[AgentRun] = relationship(back_populates="artifacts")
    task: Mapped[PlanTask | None] = relationship(foreign_keys=[task_id])
    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])


class AgentCheckpoint(TimestampMixin, Base):
    """A point where the runtime deliberately hands control back to the student.

    Created with ``question`` so the UI can ask something specific, and resolved
    with the student's own ``response``. The runtime never answers its own
    question, which is what keeps supervised mode supervised.
    """

    __tablename__ = "agent_checkpoints"
    __table_args__ = (
        Index("ix_agent_checkpoints_run_id", "run_id"),
        Index("ix_agent_checkpoints_run_status", "run_id", "status"),
        Index("ix_agent_checkpoints_task_id", "task_id"),
        CheckConstraint(
            "status IN ('PENDING','RESOLVED','CANCELLED','EXPIRED')",
            name="status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plan_tasks.id", name="fk_agent_checkpoint_task", ondelete="SET NULL"),
        nullable=True,
    )
    checkpoint_type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=AgentCheckpointType.CLARIFICATION.value
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentCheckpointStatus.PENDING.value
    )
    question: Mapped[str] = mapped_column(Text, nullable=False)
    #: Why this could not proceed without a person. Shown in the UI alongside the
    #: question so "please choose" and "you must choose" are distinguishable.
    context: Mapped[str | None] = mapped_column(Text, nullable=True)
    options: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    response: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Optional structured UI envelope emitted by the runtime.
    ui: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: Set when a checkpoint expires without an answer so a blocked run cannot be
    #: resumed into work the student never agreed to.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    run: Mapped[AgentRun] = relationship(back_populates="checkpoints")
    task: Mapped[PlanTask | None] = relationship(foreign_keys=[task_id])
    resolved_by: Mapped[User | None] = relationship(foreign_keys=[resolved_by_id])
    interactions: Mapped[list[AgentInteraction]] = relationship(
        back_populates="checkpoint"
    )


class AgentInteraction(TimestampMixin, Base):
    """A durable human-in-the-loop interaction bound to an exact operation.

    Interactions are created by the runtime to pause work until a valid,
    authorized response is received. Each interaction is bound to a specific
    operation (tool/operation/target/params) and can only authorize that scope.
    """

    __tablename__ = "agent_interactions"
    __table_args__ = (
        Index("ix_agent_interactions_run_id", "run_id"),
        Index("ix_agent_interactions_assignment_id", "assignment_id"),
        Index("ix_agent_interactions_workspace_id", "workspace_id"),
        Index("ix_agent_interactions_run_status", "run_id", "status"),
        Index("ix_agent_interactions_status", "status"),
        Index("ix_agent_interactions_checkpoint_id", "checkpoint_id"),
        Index("ix_agent_interactions_owner_id", "owner_id"),
        Index("ix_agent_interactions_expires_at", "expires_at"),
        CheckConstraint(
            "status IN ('PENDING','SUBMITTED','ACCEPTED','REJECTED','EXPIRED','CANCELLED')",
            name="agent_interactions_status_valid",
        ),
        CheckConstraint(
            "risk IN ('LOW','MEDIUM','HIGH','CRITICAL')",
            name="agent_interactions_risk_valid",
        ),
        CheckConstraint(
            "priority IN ('LOW','NORMAL','HIGH','URGENT')",
            name="agent_interactions_priority_valid",
        ),
        CheckConstraint(
            "interaction_type IN ('CLARIFICATION','USER_DECISION','PLAN_APPROVAL','TASK_APPROVAL',"
            "'TOOL_PERMISSION','EXECUTION_APPROVAL','ARTIFACT_REVIEW','ARTIFACT_APPROVAL',"
            "'DESTRUCTIVE_ACTION_APPROVAL','EXTERNAL_ACTION_APPROVAL','CONFLICT_RESOLUTION',"
            "'EXCEPTION_RESOLUTION','OTHER')",
            name="agent_interactions_type_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plan_tasks.id", name="fk_agent_interaction_task", ondelete="SET NULL"),
        nullable=True,
    )
    checkpoint_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "agent_checkpoints.id", name="fk_agent_interaction_checkpoint", ondelete="SET NULL"
        ),
        nullable=True,
    )
    owner_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    interaction_type: Mapped[str] = mapped_column(
        String(40), nullable=False, default=AgentInteractionType.OTHER.value
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentInteractionStatus.PENDING.value
    )
    risk: Mapped[str] = mapped_column(
        String(10), nullable=False, default=AgentInteractionRisk.LOW.value
    )
    priority: Mapped[str] = mapped_column(
        String(10), nullable=False, default=AgentInteractionPriority.NORMAL.value
    )
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    context: Mapped[str | None] = mapped_column(Text, nullable=True)
    options: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    #: Bound operation scope - cannot authorize unrelated operations
    operation_binding: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: Validated UI envelope for registered components only
    ui: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    run: Mapped[AgentRun] = relationship(back_populates="interactions")
    assignment: Mapped[Assignment] = relationship()
    workspace: Mapped[Workspace] = relationship()
    task: Mapped[PlanTask | None] = relationship(foreign_keys=[task_id])
    checkpoint: Mapped[AgentCheckpoint | None] = relationship(back_populates="interactions")
    owner: Mapped[User | None] = relationship(foreign_keys=[owner_id])
    responses: Mapped[list[AgentInteractionResponse]] = relationship(
        back_populates="interaction",
        cascade="all, delete-orphan",
        order_by="AgentInteractionResponse.version",
    )


class AgentInteractionResponse(Base):
    """Immutable decision history for an interaction."""

    __tablename__ = "agent_interaction_responses"
    __table_args__ = (
        Index("ix_agent_interaction_responses_interaction_id", "interaction_id"),
        Index("ix_agent_interaction_responses_run_id", "run_id"),
        Index("ix_agent_interaction_responses_responder_id", "responder_id"),
        UniqueConstraint("interaction_id", "version", name="uq_agent_interaction_response_version"),
        CheckConstraint(
            "status IN ('SUBMITTED','ACCEPTED','REJECTED')",
            name="agent_interaction_responses_status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    interaction_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_interactions.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    responder_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    response_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    artifacts: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    diff: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    operation_binding_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    interaction: Mapped[AgentInteraction] = relationship(back_populates="responses")
    responder: Mapped[User | None] = relationship(foreign_keys=[responder_id])


class AgentEvent(Base):
    """The durable, user-safe activity stream for one run.

    Append-only and time-ordered so the activity panel can page it. ``summary`` is
    written for a person; the structured detail sits in ``metadata_json``. This is
    deliberately *not* a reasoning trace.
    """

    __tablename__ = "agent_events"
    __table_args__ = (
        UniqueConstraint("run_id", "sequence", name="uq_agent_events_run_sequence"),
        Index("ix_agent_events_run_id_created_at", "run_id", "created_at"),
        Index("ix_agent_events_run_id_sequence", "run_id", "sequence"),
        Index("ix_agent_events_run_type", "run_id", "event_type"),
        Index("ix_agent_events_correlation_id", "correlation_id"),
        Index("ix_agent_events_trace_id", "trace_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    #: Per-run monotonic counter. ``created_at`` alone is not enough: several
    #: events can share a timestamp within one step.
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(60), nullable=False, index=True)
    #: User-safe one-line description. Never raw model output.
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    task_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plan_tasks.id", name="fk_agent_event_task", ondelete="SET NULL"),
        nullable=True,
    )
    execution_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "agent_task_executions.id", name="fk_agent_event_execution", ondelete="SET NULL"
        ),
        nullable=True,
    )
    workspace_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    assignment_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    causation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    span_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="INFO")
    source_component: Mapped[str] = mapped_column(
        String(40), nullable=False, default="agent.runtime"
    )
    outcome: Mapped[str | None] = mapped_column(String(30), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    run: Mapped[AgentRun] = relationship(back_populates="events")
    task: Mapped[PlanTask | None] = relationship(foreign_keys=[task_id])
    execution: Mapped[AgentTaskExecution | None] = relationship(foreign_keys=[execution_id])


class AgentDecision(Base):
    """A structured decision the runtime took, with its outcome.

    This is the record of *what was decided and what happened*, written by the
    runtime after validation, never by the model directly. ``action`` is
    constrained to :class:`AgentAction`, and ``validation_errors`` retains what
    was rejected so a model that keeps producing invalid output is visible rather
    than merely retried.
    """

    __tablename__ = "agent_decisions"
    __table_args__ = (
        UniqueConstraint(
            "run_id", "iteration", "slot", name="uq_agent_decision_iteration_slot"
        ),
        Index("ix_agent_decisions_run_id", "run_id"),
        Index("ix_agent_decisions_action", "action"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False
    )
    #: The runtime loop iteration that produced this decision.
    iteration: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Position of the decision within one iteration. A step that spends tool
    #: calls records one decision per call plus the final decision, each with a
    #: distinct slot, so one iteration is auditable as a sequence rather than
    #: being shrunk to a single row. Plain decisions use slot 0.
    slot: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    action: Mapped[str] = mapped_column(String(30), nullable=False)
    #: Concise, structured rationale. The only explanation the runtime stores.
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    expected_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    model: Mapped[str | None] = mapped_column(String(160), nullable=True)
    model_tier: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: Validated action payload: task key, artifact id, question, and so on.
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    #: What the runtime did about it. A decision with no outcome is a decision
    #: the runtime never acted on, which is worth seeing.
    outcome: Mapped[str | None] = mapped_column(String(40), nullable=True)
    executed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    run: Mapped[AgentRun] = relationship(back_populates="decisions")


class ExecutionJob(TimestampMixin, Base):
    """One requested execution of untrusted academic work.

    This is the durable record that ties a workload to the user, workspace,
    assignment, agent run and task it was requested for, so authorization can be
    checked against the whole chain and so the traceability required by Phase 10
    verification exists before the run does.

    Nothing here names a host command. ``execution_type`` selects an approved,
    versioned runtime adapter, and ``options_json`` is validated against an
    allowlist — a client cannot turn a job into an arbitrary host invocation.
    """

    __tablename__ = "execution_jobs"
    __table_args__ = (
        Index("ix_execution_jobs_workspace_id", "workspace_id"),
        Index("ix_execution_jobs_assignment_id", "assignment_id"),
        Index("ix_execution_jobs_agent_run_id", "agent_run_id"),
        Index("ix_execution_jobs_status", "status"),
        Index("ix_execution_jobs_status_queued_at", "status", "queued_at"),
        Index("ix_execution_jobs_requested_by_id", "requested_by_id"),
        #: Partial-unique like the agent run key: a missing key is allowed, but a
        #: repeated one must collide so a retried request cannot start two jobs.
        Index(
            "ix_execution_jobs_idempotency_key",
            "idempotency_key",
            unique=True,
            sqlite_where=sqlalchemy.text("idempotency_key IS NOT NULL"),
            postgresql_where=sqlalchemy.text("idempotency_key IS NOT NULL"),
        ),
        CheckConstraint(
            "status IN ('CREATED', 'VALIDATING', 'REJECTED', 'QUEUED', 'STARTING', "
            "'RUNNING', 'COLLECTING_RESULTS', 'SUCCEEDED', 'FAILED', 'TIMED_OUT', "
            "'CANCEL_REQUESTED', 'CANCELLED', 'RESOURCE_LIMIT_EXCEEDED', "
            "'CLEANUP_PENDING')",
            name="status_valid",
        ),
        CheckConstraint(
            "cleanup_status IN ('PENDING', 'CLEANED', 'FAILED', 'SKIPPED')",
            name="cleanup_status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    #: SET NULL on delete: removing an assignment must not erase the record that
    #: untrusted code ran for it.
    assignment_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignments.id", ondelete="SET NULL"),
        nullable=True,
    )
    agent_run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True
    )
    task_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("plan_tasks.id", name="fk_execution_job_task", ondelete="SET NULL"),
        nullable=True,
    )
    requested_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    execution_type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=ExecutionType.OTHER.value
    )
    backend: Mapped[str | None] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=ExecutionJobStatus.CREATED.value
    )
    resource_profile: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    #: The entrypoint file the adapter will run, validated to stay inside the
    #: workspace. Nullable because a build/test job may have no single entrypoint.
    entrypoint: Mapped[str | None] = mapped_column(String(255), nullable=True)
    options_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    #: References (as strings) to inputs: agent artifacts and/or assignment
    #: documents. Resolved and authorized server-side, never trusted from the body.
    input_artifact_ids: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    output_artifact_ids: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    #: Snapshot of the enforced limits, so a later config change cannot rewrite
    #: what a completed job was actually bounded by.
    limits_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Compare-and-swap coordination, mirroring the agent runtime: a worker claims
    #: a queued job by moving ``lock_version`` forward, so a redelivered message
    #: cannot start two sandboxes.
    lock_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Storage keys for the full, bounded stdout/stderr. The bodies never sit in
    #: the row; only a bounded excerpt below does.
    stdout_ref: Mapped[str | None] = mapped_column(String(500), nullable=True)
    stderr_ref: Mapped[str | None] = mapped_column(String(500), nullable=True)
    result_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    failure_class: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cleanup_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ExecutionCleanupStatus.PENDING.value
    )

    workspace: Mapped[Workspace] = relationship()
    assignment: Mapped[Assignment | None] = relationship()
    agent_run: Mapped[AgentRun | None] = relationship(foreign_keys=[agent_run_id])
    task: Mapped[PlanTask | None] = relationship(foreign_keys=[task_id])
    requested_by: Mapped[User | None] = relationship(foreign_keys=[requested_by_id])
    attempts: Mapped[list[ExecutionAttempt]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="ExecutionAttempt.attempt"
    )
    artifacts: Mapped[list[ExecutionArtifact]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )
    events: Mapped[list[ExecutionEvent]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class ExecutionAttempt(Base):
    """One attempt at one execution job.

    A retry writes a new row rather than mutating the previous one, matching the
    agent runtime's attempt model: the evidence of *how* an attempt failed is what
    makes the failure class and the retry policy meaningful.
    """

    __tablename__ = "execution_attempts"
    __table_args__ = (
        UniqueConstraint("job_id", "attempt", name="uq_execution_attempt"),
        Index("ix_execution_attempts_job_id", "job_id"),
        Index("ix_execution_attempts_status", "status"),
        CheckConstraint(
            "status IN ('SUCCEEDED', 'FAILED', 'TIMED_OUT', 'RESOURCE_LIMIT_EXCEEDED', "
            "'CANCELLED', 'REJECTED')",
            name="status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("execution_jobs.id", ondelete="CASCADE"), nullable=False
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=ExecutionAttemptStatus.FAILED.value
    )
    backend: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: Opaque identifier of the concrete sandbox (container id, run id). Never a
    #: host path; used only for reconciliation.
    sandbox_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stdout_ref: Mapped[str | None] = mapped_column(String(500), nullable=True)
    stderr_ref: Mapped[str | None] = mapped_column(String(500), nullable=True)
    stdout_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    stderr_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    diagnostics: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    resource_usage: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failure_class: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    job: Mapped[ExecutionJob] = relationship(back_populates="attempts")


class ExecutionArtifact(Base):
    """A file an execution produced, backed by ``StorageService``.

    Large outputs live in storage, never in the row: the database holds the key,
    the size and the kind. ``agent_artifact_id`` links to the run-scoped
    ``AgentArtifact`` when the execution belongs to an agent run, so the agent's
    artifact and the execution's raw file are the same object seen two ways rather
    than two copies that can drift.
    """

    __tablename__ = "execution_artifacts"
    __table_args__ = (
        Index("ix_execution_artifacts_job_id", "job_id"),
        Index("ix_execution_artifacts_workspace_id", "workspace_id"),
        Index("ix_execution_artifacts_attempt_id", "attempt_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("execution_jobs.id", ondelete="CASCADE"), nullable=False
    )
    attempt_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("execution_attempts.id", ondelete="SET NULL"), nullable=True
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    agent_artifact_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_artifacts.id", ondelete="SET NULL"), nullable=True
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str | None] = mapped_column(String(500), nullable=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    mime_type: Mapped[str | None] = mapped_column(String(120), nullable=True)
    kind: Mapped[str] = mapped_column(
        String(30), nullable=False, default=ExecutionArtifactKind.OTHER.value
    )
    ownership: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentArtifactOwnership.AGENT_OWNED.value
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    job: Mapped[ExecutionJob] = relationship(back_populates="artifacts")
    attempt: Mapped[ExecutionAttempt | None] = relationship()


class ExecutionEvent(Base):
    """Append-only security and operational telemetry for one job (§30).

    Deliberately carries no source code and no secrets: ``summary`` is a sentence
    for a person and ``metadata_json`` is bounded structured detail. Ordinary
    compiler errors are ``EXECUTION_FAILED``; only a real policy breach is
    ``POLICY_VIOLATION_DETECTED``.
    """

    __tablename__ = "execution_events"
    __table_args__ = (
        UniqueConstraint("job_id", "sequence", name="uq_execution_events_job_sequence"),
        Index("ix_execution_events_job_id_created_at", "job_id", "created_at"),
        Index("ix_execution_events_event_type", "event_type"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("execution_jobs.id", ondelete="CASCADE"), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    job: Mapped[ExecutionJob] = relationship(back_populates="events")


class VerificationRun(TimestampMixin, Base):
    """One execution of the Phase 10 verification pipeline.

    Tenant-scoped like every other workspace resource: ``workspace_id`` is
    denormalised from the assignment so authorisation checks never need a join
    and cross-tenant access is a single-column comparison away from impossible.
    The report body itself is bounded structured JSON; raw artifact content
    stays in ``agent_artifacts``/storage, never duplicated here.
    """

    __tablename__ = "verification_runs"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "idempotency_key", name="uq_verification_run_idempotency"
        ),
        Index("ix_verification_runs_assignment_id", "assignment_id"),
        Index("ix_verification_runs_workspace_id", "workspace_id"),
        Index("ix_verification_runs_assignment_status", "assignment_id", "status"),
        Index("ix_verification_runs_created_at", "created_at"),
        CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED','CANCELLED')",
            name="ck_verification_runs_status",
        ),
        CheckConstraint(
            "scope_kind IN ('FULL','PARTIAL','ARTIFACT','REQUIREMENT','RE_VERIFICATION')",
            name="ck_verification_runs_scope_kind",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    #: The agent run whose work was verified, when verification came from the
    #: runtime. Nullable: verification can also be requested manually.
    agent_run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True
    )
    #: The prior run this re-verification compares against, for RE_VERIFICATION.
    previous_run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("verification_runs.id", ondelete="SET NULL"), nullable=True
    )
    trigger: Mapped[str] = mapped_column(String(30), nullable=False, default="MANUAL")
    scope_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="FULL")
    #: Narrowed scope: artifact ids, requirement ids or validator names.
    scope_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=VerificationRunStatus.PENDING.value, index=True
    )
    #: Aggregated pipeline outcome (``VerificationStatus`` value).
    verdict: Mapped[str | None] = mapped_column(String(20), nullable=True)
    completion_percentage: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summary_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    #: Idempotency for repeated requests with the same intent.
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    findings: Mapped[list[VerificationFinding]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    evidence: Mapped[list[VerificationEvidence]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    requirement_results: Mapped[list[RequirementVerification]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    rubric_scores: Mapped[list[RubricEvaluation]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class VerificationFinding(TimestampMixin, Base):
    """One finding a validator produced, with severity and traceability."""

    __tablename__ = "verification_findings"
    __table_args__ = (
        Index("ix_verification_findings_run_id", "run_id"),
        Index("ix_verification_findings_run_severity", "run_id", "severity"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("verification_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    validator_name: Mapped[str] = mapped_column(String(80), nullable=False)
    validator_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    level: Mapped[str] = mapped_column(String(20), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    recommendation: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Requirement codes and artifact ids the finding is about.
    requirement_codes: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    artifact_ids: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    #: True when the finding comes from a heuristic marker, not an observed fact.
    heuristic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    run: Mapped[VerificationRun] = relationship(back_populates="findings")


class VerificationEvidence(TimestampMixin, Base):
    """An evidence record backing verification conclusions.

    ``content`` is bounded structured material (test output, a recomputation, a
    parsed reference list). An AI's explanation of its own reasoning is never
    stored as evidence: only ``method``-labelled tool, deterministic or external
    records qualify.
    """

    __tablename__ = "verification_evidence"
    __table_args__ = (
        Index("ix_verification_evidence_run_id", "run_id"),
        Index("ix_verification_evidence_run_kind", "run_id", "kind"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("verification_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    validator_name: Mapped[str] = mapped_column(String(80), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    source: Mapped[str] = mapped_column(String(200), nullable=False)
    #: ``VerificationMethod`` value: how this evidence was produced.
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    artifact_ids: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)

    run: Mapped[VerificationRun] = relationship(back_populates="evidence")


class RequirementVerification(TimestampMixin, Base):
    """Per-requirement verdict for one run, with its explanation."""

    __tablename__ = "verification_requirement_results"
    __table_args__ = (
        UniqueConstraint("run_id", "requirement_id", name="uq_verification_req_result"),
        Index("ix_verification_req_results_run_id", "run_id"),
        Index("ix_verification_req_results_requirement_id", "requirement_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("verification_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    requirement_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assignment_requirements.id", ondelete="CASCADE"),
        nullable=False,
    )
    requirement_code: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False, default="")

    run: Mapped[VerificationRun] = relationship(back_populates="requirement_results")


class RubricEvaluation(TimestampMixin, Base):
    """One rubric criterion's estimated score for one run.

    ``score`` is a normalised estimate in [0, 1]; the run's ``summary_json``
    records the scale and the fact that it is an estimate, never an instructor
    grade.
    """

    __tablename__ = "verification_rubric_scores"
    __table_args__ = (
        UniqueConstraint("run_id", "criterion_id", name="uq_verification_rubric_score"),
        Index("ix_verification_rubric_scores_run_id", "run_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("verification_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    criterion_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("evaluation_criteria.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    justification: Mapped[str] = mapped_column(Text, nullable=False, default="")
    improvement: Mapped[str | None] = mapped_column(Text, nullable=True)

    run: Mapped[VerificationRun] = relationship(back_populates="rubric_scores")


class Conversation(TimestampMixin, Base):
    """One persistent student↔Agent workspace thread.

    Phase: Agent Workspace. A conversation is the durable container the
    workspace UI renders; it may be bound to a course and/or an assignment
    (both nullable — general questions have no binding). Bindings are
    validated server-side: the caller must already belong to the workspace
    and, when binding an assignment, to that assignment's workspace.

    Tenant scoping follows the house pattern: ``workspace_id`` is
    denormalised so authorisation is a single-column comparison. Rows are
    never hard-deleted by this module — ``DELETED`` is a soft state excluded
    from listings.
    """

    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conversations_workspace_id", "workspace_id"),
        Index(
            "ix_conversations_workspace_status_last",
            "workspace_id",
            "status",
            "last_message_at",
        ),
        Index("ix_conversations_user_id", "user_id"),
        Index("ix_conversations_assignment_id", "assignment_id"),
        CheckConstraint(
            "status IN ('ACTIVE','ARCHIVED','DELETED')",
            name="ck_conversations_status",
        ),
    )

    # Time-ordered: the sidebar orders by activity, but ties need a stable,
    # monotonic tiebreaker and the message cursor protocol uses the same idea.
    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    course_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("courses.id", ondelete="SET NULL"), nullable=True
    )
    assignment_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="New conversation")
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ConversationStatus.ACTIVE.value
    )
    #: Denormalised for the sidebar preview; truncated server-side.
    last_preview: Mapped[str | None] = mapped_column(String(300), nullable=True)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_message_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)

    messages: Mapped[list[ConversationMessage]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan", passive_deletes=True
    )


class ConversationMessage(Base):
    """One immutable-at-rest message in a conversation.

    Ordering is by ``id`` (time-ordered UUID) — no sequence counter to collide
    under concurrency, and the cursor protocol is simply "everything after id
    X". User edits never rewrite history in place: the prior content is kept
    in ``edit_history_json`` and ``edited_revision`` is bumped, so the record
    is auditable and the workspace can show what changed. ``AGENT`` messages
    are written exclusively by backend bridge code from real run outcomes.
    """

    __tablename__ = "conversation_messages"
    __table_args__ = (
        Index("ix_conversation_messages_conversation_id", "conversation_id", "id"),
        Index("ix_conversation_messages_workspace_id", "workspace_id"),
        CheckConstraint(
            "role IN ('USER','AGENT','SYSTEM')",
            name="ck_conversation_messages_role",
        ),
        CheckConstraint(
            "kind IN ('TEXT','ARTIFACT','VERIFICATION','RUN_SUMMARY','SYSTEM_NOTICE')",
            name="ck_conversation_messages_kind",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    conversation_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ConversationRole.USER.value
    )
    kind: Mapped[str] = mapped_column(String(30), nullable=False, default=MessageKind.TEXT.value)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    #: Pointers to the source of truth for reference messages (artifact_id,
    #: run_id, verification_run_id). Redacted like every other metadata field.
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: 1 = original; +1 per accepted edit. Prior contents kept in edit history.
    edited_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    edit_history_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


# ---------------------------------------------------------------------------
# ML intelligence layer
# ---------------------------------------------------------------------------


class MLDataset(TimestampMixin, Base):
    """One immutable training snapshot.

    Rows are never edited: a retrain produces a new version, and a model row
    points at the snapshot it was fitted on. ``split`` records exactly how the
    temporal/group split was made, so a reported metric can be re-derived from
    the same rows instead of trusted.
    """

    __tablename__ = "ml_datasets"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "task", "version", name="uq_ml_datasets_workspace_task_version"
        ),
        CheckConstraint(
            "task IN ('TASK_DURATION', 'TASK_FAILURE')",
            name="task_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    #: Training snapshots belong to the tenant whose outcomes produced them.
    #: Scoping the dataset and the model it fits keeps one workspace's learning
    #: from serving another's students.
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    task: Mapped[str] = mapped_column(String(40), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    feature_version: Mapped[str] = mapped_column(String(60), nullable=False)
    rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    groups: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: What the label means and how it was derived, as data rather than prose.
    label_spec: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: Cut positions and row counts of the temporal/group split.
    split: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: Where the rows came from, e.g. ``OUTCOME_LOG`` or a fixture reference.
    source: Mapped[str] = mapped_column(String(120), nullable=False, default="OUTCOME_LOG")


class MLModel(TimestampMixin, Base):
    """One versioned model artifact and its evaluation record.

    ``gate_passed`` is the offline gate's answer, not a human opinion. A model
    can only leave ``EXPERIMENTAL`` when it is true, and only ``PRODUCTION``
    rows are ever loaded for serving.
    """

    __tablename__ = "ml_models"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "task", "version", name="uq_ml_models_workspace_task_version"
        ),
        Index("ix_ml_models_workspace_task_status", "workspace_id", "task", "status"),
        CheckConstraint("task IN ('TASK_DURATION', 'TASK_FAILURE')", name="task_valid"),
        CheckConstraint(
            "status IN ('EXPERIMENTAL', 'VALIDATED', 'STAGING', 'PRODUCTION', "
            "'DEPRECATED', 'ARCHIVED')",
            name="status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    task: Mapped[str] = mapped_column(String(40), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=MLModelStatus.EXPERIMENTAL.value
    )
    artifact_kind: Mapped[str] = mapped_column(String(30), nullable=False, default="linear-v1")
    #: Server-relative path. Absolute paths would leak deployment layout and
    #: make the registry non-portable across environments.
    artifact_path: Mapped[str] = mapped_column(String(500), nullable=False)
    feature_version: Mapped[str] = mapped_column(String(60), nullable=False)
    #: Holdout metrics plus the baseline comparison they were judged against.
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    baselines: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    dataset_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ml_datasets.id", ondelete="SET NULL"), nullable=True
    )
    gate_passed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    dataset: Mapped[MLDataset | None] = relationship()


class MLPrediction(Base):
    """A prediction recorded before its outcome was known.

    The feature values are stored *as computed at inference time*, not
    re-derived later. Training reads these snapshots, which is what keeps the
    training and serving feature definitions from drifting apart. ``run_id`` is
    deliberately not a foreign key: training history must survive the deletion
    of a run (workspace deletion is the retention boundary).
    """

    __tablename__ = "ml_predictions"
    __table_args__ = (
        Index("ix_ml_predictions_task_created", "task", "created_at"),
        Index("ix_ml_predictions_workspace_created", "workspace_id", "created_at"),
        Index("ix_ml_predictions_run_id", "run_id"),
        Index("ix_ml_predictions_subject", "subject_kind", "subject_id"),
        CheckConstraint("task IN ('TASK_DURATION', 'TASK_FAILURE')", name="task_valid"),
        CheckConstraint("subject_kind IN ('PLAN_TASK')", name="subject_kind_valid"),
        CheckConstraint("source IN ('MODEL', 'BASELINE')", name="source_valid"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    task: Mapped[str] = mapped_column(String(40), nullable=False)
    subject_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="PLAN_TASK")
    subject_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    run_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    model_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ml_models.id", ondelete="SET NULL"), nullable=True
    )
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default=PredictionSource.BASELINE.value
    )
    #: Which model or baseline produced it. A baseline carries its own
    #: version string so a baseline prediction is never mistaken for a model's.
    model_version: Mapped[str] = mapped_column(String(60), nullable=False)
    feature_version: Mapped[str] = mapped_column(String(60), nullable=False)
    features: Mapped[dict[str, float]] = mapped_column(JSON, nullable=False, default=dict)
    prediction: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    model: Mapped[MLModel | None] = relationship()


class MLOutcome(Base):
    """The measured result for one recorded prediction.

    One row per prediction, written when the subject reaches a state that can
    be scored. ``actual`` carries the observed values (duration, success) so a
    label definition change is visible in the data rather than guessed.
    """

    __tablename__ = "ml_outcomes"
    __table_args__ = (
        UniqueConstraint("prediction_id", name="uq_ml_outcomes_prediction"),
        Index("ix_ml_outcomes_status", "status"),
        CheckConstraint("status IN ('RESOLVED', 'VOID')", name="status_valid"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    prediction_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("ml_predictions.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=OutcomeStatus.RESOLVED.value
    )
    actual: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="AGENT_EXECUTION")
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    prediction: Mapped[MLPrediction] = relationship()


# ---------------------------------------------------------------------------
# Phase 12: academic memory and retrieval-augmented generation.
#
# Storage is deliberately relational. The corpus that matters here is one
# student's courses and assignments, not a web-scale collection, so candidates
# are filtered in SQL by workspace/course/assignment and scored in process.
# There is no second datastore whose filters could disagree with this one.
# ---------------------------------------------------------------------------


class DocumentVersion(Base):
    """One immutable parsed source of a document.

    A document row is the upload; a version is the exact bytes an index was
    built from. Re-ingesting changed bytes creates a new version rather than
    rewriting history, so a citation can always name the version it read.
    """

    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("document_id", "version", name="uq_document_versions_version"),
        Index("ix_document_versions_document_id", "document_id"),
        Index("ix_document_versions_sha256", "sha256"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    extraction_version: Mapped[str] = mapped_column(String(40), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DocumentIngestionJob(Base):
    """The recorded outcome of one ingestion attempt.

    ``idempotency_key`` hashes the source bytes, parser version, chunker
    version and embedding identity. Re-posting the same document therefore
    returns the existing READY job instead of duplicating chunks, while a
    changed chunker or embedding model produces a new index over the same
    version.
    """

    __tablename__ = "document_ingestion_jobs"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "idempotency_key", name="uq_document_ingestion_jobs_key"
        ),
        Index("ix_document_ingestion_jobs_document_id", "document_id"),
        Index("ix_document_ingestion_jobs_status", "status"),
        Index(
            "ix_document_ingestion_jobs_queue", "status", "next_attempt_at"
        ),
        CheckConstraint(
            "status IN ('PENDING','PROCESSING','READY','PARTIAL','UNSUPPORTED','FAILED')",
            name="ck_document_ingestion_jobs_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    document_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    document_version_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=DocumentIngestionStatus.PENDING.value
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(120), nullable=False)
    #: Non-fatal note about a successful run, e.g. that OCR was used or that an
    #: archive member was skipped. A ``PARTIAL`` job also carries its failure
    #: code; this field never hides a failure.
    warning: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: The user who requested the attempt. A queued job runs outside the
    #: request, so the audit event cannot rely on request state.
    requested_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: Earliest time a PENDING job may be claimed. Backoff pushes it forward.
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Set while a worker owns the job. An expired lease means the worker died
    #: and the job may be claimed again.
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Stable machine-readable reason. ``None`` on success.
    failure_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    section_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    embedded_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    token_estimate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    embedding_model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    embedding_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    embedding_dimension: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DocumentSection(Base):
    """A located structural unit: page, slide, sheet or heading."""

    __tablename__ = "document_sections"
    __table_args__ = (
        UniqueConstraint(
            "document_version_id", "ordinal", name="uq_document_sections_ordinal"
        ),
        Index("ix_document_sections_document_id", "document_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    document_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    heading: Mapped[str | None] = mapped_column(String(300), nullable=True)
    level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Member path when the section came from an expanded archive.
    source_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    page_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    char_start: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    text: Mapped[str] = mapped_column(Text, nullable=False)


class DocumentChunk(Base):
    """A retrievable span, carrying the filters that isolate it.

    ``workspace_id``/``course_id``/``assignment_id`` are denormalised on the
    chunk on purpose. Retrieval filters these columns in SQL, so a query cannot
    even load another tenant's rows to score them; a join-only design would put
    isolation in application code after the fact.
    """

    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint(
            "document_version_id", "ordinal", name="uq_document_chunks_ordinal"
        ),
        Index("ix_document_chunks_document_id", "document_id"),
        Index("ix_document_chunks_scope", "workspace_id", "course_id", "assignment_id"),
        Index("ix_document_chunks_content_hash", "content_hash"),
        Index("ix_document_chunks_section_id", "section_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    document_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    document_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    section_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("document_sections.id", ondelete="SET NULL"), nullable=True
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    course_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("courses.id", ondelete="CASCADE"), nullable=False
    )
    assignment_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    char_start: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    token_estimate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunker_version: Mapped[str] = mapped_column(String(40), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ChunkEmbedding(Base):
    """A vector and the exact identity of the space it lives in.

    Uniqueness is ``(chunk_id, model, model_version)``: re-embedding the same
    chunk with a new model adds a row, and retrieval reads only rows matching
    the configured identity. Mixing spaces is therefore impossible to do by
    accident and visible when it happens deliberately.
    """

    __tablename__ = "chunk_embeddings"
    __table_args__ = (
        UniqueConstraint(
            "chunk_id", "model", "model_version", name="uq_chunk_embeddings_identity"
        ),
        Index("ix_chunk_embeddings_space", "model", "model_version", "dimension"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    chunk_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("document_chunks.id", ondelete="CASCADE"), nullable=False
    )
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    model_version: Mapped[str] = mapped_column(String(40), nullable=False)
    dimension: Mapped[int] = mapped_column(Integer, nullable=False)
    vector: Mapped[list[float]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AcademicMemory(Base):
    """One reviewable memory row.

    Provenance is not a label added at render time: ``source_type`` is stored,
    and a model summary cannot become a student fact by being displayed. The
    owner (``user_id``) can always edit or delete it, and ``superseded_by_id``
    keeps a conflict visible instead of silently overwriting the prior value.
    """

    __tablename__ = "academic_memories"
    __table_args__ = (
        Index("ix_academic_memories_workspace_user", "workspace_id", "user_id", "category"),
        Index("ix_academic_memories_workspace_assignment", "workspace_id", "assignment_id"),
        Index("ix_academic_memories_workspace_course", "workspace_id", "course_id"),
        Index("ix_academic_memories_review_status", "review_status"),
        Index("ix_academic_memories_expires_at", "expires_at"),
        CheckConstraint(
            "category IN ("
            "'STUDENT_PROFILE','COURSE','ASSIGNMENT','EPISODIC','SEMANTIC','PROCEDURAL'"
            ")",
            name="ck_academic_memories_category",
        ),
        CheckConstraint(
            "scope IN ('USER','WORKSPACE','COURSE','ASSIGNMENT')",
            name="ck_academic_memories_scope",
        ),
        CheckConstraint(
            "source_type IN ('USER_FACT','SYSTEM_OBSERVATION','LLM_SUMMARY','SOURCE_EVIDENCE')",
            name="ck_academic_memories_source_type",
        ),
        CheckConstraint(
            "review_status IN ('PENDING','APPROVED','REJECTED','SUPERSEDED')",
            name="ck_academic_memories_review_status",
        ),
        CheckConstraint(
            "sensitivity IN ('NORMAL','SENSITIVE')",
            name="ck_academic_memories_sensitivity",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    category: Mapped[str] = mapped_column(String(30), nullable=False)
    scope: Mapped[str] = mapped_column(String(20), nullable=False, default=MemoryScope.USER.value)
    course_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("courses.id", ondelete="SET NULL"), nullable=True
    )
    assignment_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="SET NULL"), nullable=True
    )
    key: Mapped[str] = mapped_column(String(160), nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    #: Optional machine-readable form. Never the only copy of ``value``.
    structured_value: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    source_type: Mapped[str] = mapped_column(
        String(30), nullable=False, default=MemorySourceType.USER_FACT.value
    )
    #: Document/chunk id, conversation id or run id. Required for evidence.
    source_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    sensitivity: Mapped[str] = mapped_column(
        String(20), nullable=False, default=MemorySensitivity.NORMAL.value
    )
    consent_granted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    review_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=MemoryReviewStatus.PENDING.value
    )
    reviewed_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    superseded_by_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("academic_memories.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class RetrievalQuery(Base):
    """An audit record of one retrieval or grounded-answer request.

    It stores the locators and scores that were used, not a second copy of the
    corpus. A citation can be re-resolved against ``document_chunks`` and a
    deletion scrubs the stored locator list, so the trace does not outlive the
    evidence it points at.
    """

    __tablename__ = "retrieval_queries"
    __table_args__ = (
        Index("ix_retrieval_queries_workspace_created", "workspace_id", "created_at"),
        Index("ix_retrieval_queries_assignment_created", "assignment_id", "created_at"),
        Index("ix_retrieval_queries_user_id", "user_id"),
        CheckConstraint(
            "mode IN ('SEMANTIC','LEXICAL','HYBRID')", name="ck_retrieval_queries_mode"
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=time_ordered_uuid
    )
    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    assignment_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("assignments.id", ondelete="SET NULL"), nullable=True
    )
    course_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("courses.id", ondelete="SET NULL"), nullable=True
    )
    conversation_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    query: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default=RetrievalMode.HYBRID.value
    )
    filters_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    results_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    token_budget: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    used_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    answer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    abstained: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    grounded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    external_knowledge: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    prompt_version: Mapped[str | None] = mapped_column(String(60), nullable=True)
    model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
