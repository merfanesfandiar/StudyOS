"""API contracts for memory, ingestion, retrieval and citations."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from app.models.enums import (
    DocumentIngestionStatus,
    MemoryCategory,
    MemoryScope,
    MemorySensitivity,
    MemorySourceType,
    RetrievalMode,
)
from app.schemas.common import APIModel


class MemoryCreateRequest(APIModel):
    category: MemoryCategory
    key: str = Field(min_length=1, max_length=160)
    value: str = Field(min_length=1, max_length=20_000)
    structured_value: dict[str, Any] | None = None
    scope: MemoryScope | None = None
    course_id: UUID | None = None
    assignment_id: UUID | None = None
    source_type: MemorySourceType | None = None
    source_ref: str | None = Field(default=None, max_length=512)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    consent_granted: bool = False
    sensitivity: MemorySensitivity | None = None


class MemoryUpdateRequest(APIModel):
    value: str | None = Field(default=None, min_length=1, max_length=20_000)
    structured_value: dict[str, Any] | None = None
    consent_granted: bool | None = None
    sensitivity: MemorySensitivity | None = None


class MemoryReviewRequest(APIModel):
    #: Only a human decision is accepted; there is no "set status to anything".
    status: Literal["APPROVED", "REJECTED"]


class MemoryResponse(APIModel):
    id: str
    workspace_id: str
    category: MemoryCategory
    scope: MemoryScope
    key: str
    value: str
    structured_value: dict[str, Any] | None
    source_type: MemorySourceType
    source_ref: str | None
    confidence: float
    sensitivity: MemorySensitivity
    consent_granted: bool
    review_status: str
    course_id: str | None
    assignment_id: str | None
    reviewed_at: datetime | None
    superseded_by_id: str | None
    expires_at: datetime | None
    created_at: datetime
    updated_at: datetime
    #: Policy notes for this response (for example "pending review"). Never
    #: stored as fact; regenerated from the row on every read.
    warnings: list[str] = Field(default_factory=list)


class MemoryListResponse(APIModel):
    items: list[MemoryResponse]
    total: int
    page: int
    page_size: int


class IngestionResponse(APIModel):
    id: str
    document_id: str
    document_version_id: str | None
    status: DocumentIngestionStatus
    attempts: int
    failure_code: str | None
    last_error: str | None
    #: Non-fatal note about a successful run (OCR used, archive member skipped).
    warning: str | None = None
    section_count: int
    chunk_count: int
    embedded_count: int
    token_estimate: int
    embedding_model: str | None
    embedding_version: str | None
    embedding_dimension: int | None
    started_at: datetime | None
    finished_at: datetime | None
    #: Set while a PENDING job waits for its next attempt.
    next_attempt_at: datetime | None = None
    created_at: datetime


class IngestRequest(APIModel):
    #: Re-run even when an identical successful job already exists.
    force: bool = False


class ChunkResponse(APIModel):
    id: str
    ordinal: int
    section_ordinal: int | None
    heading: str | None
    source_path: str | None = None
    page: int | None
    char_start: int
    char_end: int
    token_estimate: int
    chunker_version: str
    content: str
    embedded: bool


class ChunkListResponse(APIModel):
    items: list[ChunkResponse]
    total: int


class RetrievalRequest(APIModel):
    query: str = Field(min_length=1, max_length=4_000)
    mode: RetrievalMode = RetrievalMode.HYBRID
    limit: int = Field(default=8, ge=1, le=50)
    token_budget: int | None = Field(default=None, ge=128, le=32_000)
    document_ids: list[UUID] = Field(default_factory=list, max_length=50)


class AnswerRequest(RetrievalRequest):
    include_external_knowledge: bool = False
    conversation_id: UUID | None = None


class RetrievalHit(APIModel):
    chunk_id: str
    document_id: str
    filename: str
    document_version: int
    page: int | None
    heading: str | None
    source_path: str | None = None
    ordinal: int
    locator: str
    quote: str
    score: float
    semantic_score: float | None
    lexical_score: float | None
    token_estimate: int


class RetrievalResponse(APIModel):
    query_id: str | None
    query: str
    mode: str
    abstained: bool
    candidate_count: int
    used_tokens: int
    budget: int
    warnings: list[str]
    results: list[RetrievalHit]


class Citation(APIModel):
    number: int
    chunk_id: str
    document_id: str
    filename: str
    document_version: int
    page: int | None
    heading: str | None
    source_path: str | None = None
    locator: str
    quote: str
    score: float


class AnswerResponse(APIModel):
    query_id: str
    query: str
    answer: str
    citations: list[Citation]
    abstained: bool
    grounded: bool
    external_knowledge: bool
    confidence: float | None
    warnings: list[str]
    used_tokens: int
    budget: int
    model: str | None
    prompt_version: str
    latency_ms: int


class CitationDetail(APIModel):
    chunk_id: str
    document_id: str
    filename: str
    document_version: int
    page: int | None
    heading: str | None
    source_path: str | None = None
    ordinal: int
    locator: str
    content: str
    chunker_version: str
    #: Resolved on read, so the link is never advertised after deletion.
    download_url: str


class IndexStatusResponse(APIModel):
    workspace_id: str
    embedding_identity: dict[str, Any]
    documents_indexed: int
    chunks: int
    embedded_current: int
    embedded_stale: int
    chunks_without_current_embedding: int
    vector_spaces: list[dict[str, Any]]
    ingestion: dict[str, int]


class PruneResponse(APIModel):
    removed: int


class RetrievalHistoryItem(APIModel):
    id: str
    query: str
    mode: str
    abstained: bool
    grounded: bool
    external_knowledge: bool
    used_tokens: int
    token_budget: int
    answer_text: str | None
    model: str | None
    created_at: datetime
    citations: list[dict[str, Any]]
