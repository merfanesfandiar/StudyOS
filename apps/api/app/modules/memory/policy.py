"""Memory policy: what may be stored, for how long, and on whose word.

The policy is a pure module so the rules can be tested without a database and
read without tracing a request. Three distinctions drive it:

* **Category.** A profile preference is durable; an episodic note about one
  conversation should expire. Retention is a category property, not a client
  suggestion.
* **Provenance.** A student fact can be authoritative for that student. A model
  summary starts PENDING and is never displayed as something the student said.
  Evidence must point at a stored row.
* **Sensitivity.** A sensitive attribute is stored only when the student
  explicitly provided it with consent. It is never inferred from behaviour by
  the system or a model; that is refused rather than silently downgraded.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.models.enums import MemoryCategory, MemoryScope, MemorySourceType


@dataclass(frozen=True, slots=True)
class MemoryPolicy:
    category: MemoryCategory
    default_scope: MemoryScope
    allowed_scopes: frozenset[MemoryScope]
    default_source: MemorySourceType
    #: Model-written summaries need a human decision before they are trusted.
    requires_review: bool
    #: ``None`` means "use the deployment-wide retention setting".
    retention_days: int | None = None


_POLICIES: dict[MemoryCategory, MemoryPolicy] = {
    MemoryCategory.STUDENT_PROFILE: MemoryPolicy(
        category=MemoryCategory.STUDENT_PROFILE,
        default_scope=MemoryScope.USER,
        allowed_scopes=frozenset({MemoryScope.USER, MemoryScope.WORKSPACE}),
        default_source=MemorySourceType.USER_FACT,
        requires_review=False,
    ),
    MemoryCategory.COURSE: MemoryPolicy(
        category=MemoryCategory.COURSE,
        default_scope=MemoryScope.COURSE,
        allowed_scopes=frozenset({MemoryScope.COURSE, MemoryScope.WORKSPACE}),
        default_source=MemorySourceType.USER_FACT,
        requires_review=False,
    ),
    MemoryCategory.ASSIGNMENT: MemoryPolicy(
        category=MemoryCategory.ASSIGNMENT,
        default_scope=MemoryScope.ASSIGNMENT,
        allowed_scopes=frozenset(
            {MemoryScope.ASSIGNMENT, MemoryScope.COURSE, MemoryScope.WORKSPACE}
        ),
        default_source=MemorySourceType.SYSTEM_OBSERVATION,
        requires_review=False,
    ),
    MemoryCategory.EPISODIC: MemoryPolicy(
        category=MemoryCategory.EPISODIC,
        default_scope=MemoryScope.WORKSPACE,
        allowed_scopes=frozenset(
            {MemoryScope.USER, MemoryScope.WORKSPACE, MemoryScope.COURSE, MemoryScope.ASSIGNMENT}
        ),
        default_source=MemorySourceType.SYSTEM_OBSERVATION,
        requires_review=False,
        retention_days=30,
    ),
    MemoryCategory.SEMANTIC: MemoryPolicy(
        category=MemoryCategory.SEMANTIC,
        default_scope=MemoryScope.WORKSPACE,
        allowed_scopes=frozenset(
            {MemoryScope.WORKSPACE, MemoryScope.COURSE, MemoryScope.ASSIGNMENT}
        ),
        default_source=MemorySourceType.SOURCE_EVIDENCE,
        requires_review=True,
    ),
    MemoryCategory.PROCEDURAL: MemoryPolicy(
        category=MemoryCategory.PROCEDURAL,
        default_scope=MemoryScope.WORKSPACE,
        allowed_scopes=frozenset({MemoryScope.USER, MemoryScope.WORKSPACE}),
        default_source=MemorySourceType.LLM_SUMMARY,
        requires_review=True,
    ),
}

#: Attribute families that require explicit student consent and may not be
#: inferred. The list is intentionally narrow and literal: it is a guardrail,
#: not a claim to detect every sensitive statement.
_SENSITIVE_TERMS: tuple[str, ...] = (
    "disability",
    "disabled",
    "medical",
    "diagnosis",
    "mental health",
    "depression",
    "anxiety disorder",
    "religion",
    "religious",
    "ethnicity",
    "ethnic",
    "race",
    "racial",
    "sexual orientation",
    "gender identity",
    "political affiliation",
    "citizenship",
    "immigration status",
    "financial aid",
    "income",
)
_SENSITIVE_PATTERN = re.compile("|".join(re.escape(term) for term in _SENSITIVE_TERMS))


def policy_for(category: MemoryCategory) -> MemoryPolicy:
    return _POLICIES[category]


def detect_sensitivity(key: str, value: str) -> bool:
    """True when the text names a protected/sensitive attribute."""
    return bool(_SENSITIVE_PATTERN.search(f"{key} {value}".lower()))


def default_expiry(
    category: MemoryCategory, settings: Settings | None = None, *, now: datetime | None = None
) -> datetime | None:
    config = settings or get_settings()
    policy = policy_for(category)
    days = policy.retention_days
    if category == MemoryCategory.EPISODIC:
        days = config.memory_episodic_retention_days
    days = days if days is not None else config.memory_retention_days
    if days <= 0:
        return None
    return (now or datetime.now(UTC)) + timedelta(days=days)


@dataclass(frozen=True, slots=True)
class ValidatedMemory:
    category: MemoryCategory
    scope: MemoryScope
    source_type: MemorySourceType
    sensitivity: str
    consent_granted: bool
    review_status: str
    expires_at: datetime | None
    warnings: tuple[str, ...] = field(default_factory=tuple)


def validate_memory(
    *,
    category: MemoryCategory,
    scope: MemoryScope | None,
    source_type: MemorySourceType | None,
    key: str,
    value: str,
    source_ref: str | None,
    consent_granted: bool,
    sensitivity: str | None,
    course_id: object | None,
    assignment_id: object | None,
    settings: Settings | None = None,
) -> ValidatedMemory:
    """Apply category, provenance and consent rules, or refuse with a stable code."""
    config = settings or get_settings()
    policy = policy_for(category)
    resolved_scope = scope or policy.default_scope
    if resolved_scope not in policy.allowed_scopes:
        raise AppError(
            422,
            "MEMORY_SCOPE_NOT_ALLOWED",
            f"{category.value} memory cannot be scoped to {resolved_scope.value}.",
            {"allowed": sorted(item.value for item in policy.allowed_scopes)},
        )
    if resolved_scope == MemoryScope.COURSE and course_id is None:
        raise AppError(422, "MEMORY_COURSE_REQUIRED", "A course-scoped memory needs a course.")
    if resolved_scope == MemoryScope.ASSIGNMENT and assignment_id is None:
        raise AppError(
            422, "MEMORY_ASSIGNMENT_REQUIRED", "An assignment-scoped memory needs an assignment."
        )

    resolved_source = source_type or policy.default_source
    if resolved_source == MemorySourceType.SOURCE_EVIDENCE and not source_ref:
        raise AppError(
            422,
            "MEMORY_SOURCE_REF_REQUIRED",
            "Evidence-backed memory needs a source reference.",
        )

    sensitive = sensitivity == "SENSITIVE" or detect_sensitivity(key, value)
    if sensitive and resolved_source != MemorySourceType.USER_FACT:
        raise AppError(
            422,
            "MEMORY_SENSITIVE_INFERENCE_REFUSED",
            "Sensitive attributes may not be inferred; they may only be recorded when "
            "the student supplies them explicitly.",
        )
    if sensitive and config.memory_sensitive_consent_required and not consent_granted:
        raise AppError(
            422,
            "MEMORY_SENSITIVE_CONSENT_REQUIRED",
            "Recording this sensitive attribute requires explicit consent.",
        )

    if resolved_source == MemorySourceType.LLM_SUMMARY:
        review_status = "PENDING"
    elif resolved_source == MemorySourceType.SOURCE_EVIDENCE:
        review_status = "PENDING"
    else:
        review_status = "APPROVED"

    warnings: list[str] = []
    if resolved_source == MemorySourceType.LLM_SUMMARY:
        warnings.append(
            "This entry was written by a model and is pending the student's review."
        )
    if resolved_source == MemorySourceType.SOURCE_EVIDENCE:
        warnings.append("This entry is a pointer to stored evidence, not a fact about the student.")

    return ValidatedMemory(
        category=category,
        scope=resolved_scope,
        source_type=resolved_source,
        sensitivity="SENSITIVE" if sensitive else "NORMAL",
        consent_granted=bool(consent_granted),
        review_status=review_status,
        expires_at=default_expiry(category, config),
        warnings=tuple(warnings),
    )
