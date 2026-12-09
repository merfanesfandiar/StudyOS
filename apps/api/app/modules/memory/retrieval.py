"""Hybrid retrieval over the relational academic index.

Ordering is computed in process, but *selection* is not: every candidate is
filtered in SQL by workspace and, when given, course, assignment and document.
A semantic index with client-supplied metadata filters is exactly the design
that leaks one tenant's notes into another's answer; this module cannot load a
row outside the caller's workspace, so there is nothing to filter afterwards.

Scoring fuses two independent signals:

* **Lexical (BM25).** Exact terms, identifiers and quoted phrases matter in
  academic work, and an embedding model can miss them.
* **Semantic (cosine).** Vectors only from the configured
  provider/model/version/dimension; other spaces are ignored and reported.

There is no reranker. A cross-encoder would add a model, a dependency and a
latency cost that this phase has not measured as beneficial; the two signal
scores are returned so an evaluation can decide otherwise with data.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.ai.embeddings import build_embedding_provider, embedding_identity
from app.core.config import Settings, get_settings
from app.core.logging import logger
from app.models import (
    Assignment,
    ChunkEmbedding,
    Document,
    DocumentChunk,
    DocumentIngestionJob,
    DocumentSection,
    DocumentVersion,
    RetrievalQuery,
)
from app.models.enums import AuditEventType, DocumentIngestionStatus, RetrievalMode
from app.services.events import record_audit

_TOKEN = re.compile(r"[a-z0-9_]+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class RetrievalFilters:
    workspace_id: UUID
    course_id: UUID | None = None
    assignment_id: UUID | None = None
    document_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    chunk_id: str
    document_id: str
    filename: str
    document_version: int
    page: int | None
    heading: str | None
    ordinal: int
    quote: str
    content: str
    semantic_score: float | None
    lexical_score: float | None
    score: float
    token_estimate: int
    chunker_version: str = ""
    #: Member path when the chunk came from an expanded archive.
    source_path: str | None = None

    def locator(self) -> str:
        """A human-checkable location. Never invents a page that was not stored."""
        parts: list[str] = []
        if self.source_path:
            parts.append(self.source_path)
        if self.page is not None:
            parts.append(f"page {self.page}")
        elif self.heading and self.heading != self.source_path:
            parts.append(f"section “{self.heading}”")
        elif not parts:
            parts.append(f"chunk {self.ordinal + 1}")
        return ", ".join(parts)

    def as_dict(self, *, include_content: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "filename": self.filename,
            "document_version": self.document_version,
            "page": self.page,
            "heading": self.heading,
            "source_path": self.source_path,
            "ordinal": self.ordinal,
            "locator": self.locator(),
            "quote": self.quote,
            "semantic_score": self.semantic_score,
            "lexical_score": self.lexical_score,
            "score": round(self.score, 6),
            "token_estimate": self.token_estimate,
        }
        if include_content:
            payload["content"] = self.content
        return payload


@dataclass(slots=True)
class RetrievalResult:
    query: str
    mode: str
    chunks: list[RetrievedChunk] = field(default_factory=list)
    used_tokens: int = 0
    budget: int = 0
    candidate_count: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def abstained(self) -> bool:
        return not self.chunks

    def as_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "mode": self.mode,
            "abstained": self.abstained,
            "candidate_count": self.candidate_count,
            "used_tokens": self.used_tokens,
            "budget": self.budget,
            "warnings": list(self.warnings),
            "results": [chunk.as_dict() for chunk in self.chunks],
        }


def _lexical_tokens(text: str) -> list[str]:
    return [token for token in _TOKEN.findall(text.lower()) if len(token) > 1]


def _bm25(query_tokens: list[str], documents: list[list[str]]) -> list[float]:
    if not query_tokens:
        return [0.0] * len(documents)
    total = len(documents)
    average_length = sum(len(document) for document in documents) / max(1, total)
    document_frequency: dict[str, int] = {}
    for document in documents:
        for token in set(document):
            document_frequency[token] = document_frequency.get(token, 0) + 1
    k1, b = 1.2, 0.75
    scores: list[float] = []
    for document in documents:
        length = len(document)
        frequencies: dict[str, int] = {}
        for token in document:
            frequencies[token] = frequencies.get(token, 0) + 1
        score = 0.0
        for token in query_tokens:
            frequency = frequencies.get(token, 0)
            if frequency == 0:
                continue
            df = document_frequency.get(token, 0)
            idf = math.log(1.0 + (total - df + 0.5) / (df + 0.5))
            denominator = frequency + k1 * (1 - b + b * length / max(1e-9, average_length))
            score += idf * frequency * (k1 + 1) / denominator
        scores.append(score)
    return scores


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


def _latest_version_ids() -> Select[tuple[UUID]]:
    """Ids of each document's current version.

    ``DocumentVersion`` keeps old sources for provenance, but those chunks are
    history: an answer must never mix a superseded source with the current one.
    """
    current = aliased(DocumentVersion)
    newest = aliased(DocumentVersion)
    return select(current.id).where(
        current.version
        == select(func.max(newest.version))
        .where(newest.document_id == current.document_id)
        .scalar_subquery()
    )


async def _candidate_chunks(
    db: AsyncSession, filters: RetrievalFilters, candidate_limit: int
) -> list[tuple[DocumentChunk, str, int]]:
    """SQL-filtered candidates plus their document filename/version.

    The filters are the authorization boundary. Callers pass a workspace they
    have already resolved through a membership check; nothing from another
    workspace can appear in the result set.
    """
    stmt = (
        select(DocumentChunk, Document.filename, DocumentVersion.version)
        .join(Document, Document.id == DocumentChunk.document_id)
        .join(DocumentVersion, DocumentVersion.id == DocumentChunk.document_version_id)
        .where(
            DocumentChunk.workspace_id == filters.workspace_id,
            DocumentChunk.document_version_id.in_(_latest_version_ids()),
        )
    )
    if filters.assignment_id is not None:
        stmt = stmt.where(DocumentChunk.assignment_id == filters.assignment_id)
    elif filters.course_id is not None:
        stmt = stmt.where(DocumentChunk.course_id == filters.course_id)
    if filters.document_ids:
        stmt = stmt.where(DocumentChunk.document_id.in_(filters.document_ids))
    stmt = stmt.order_by(DocumentChunk.created_at.desc()).limit(candidate_limit)
    return list((await db.execute(stmt)).tuples().all())


async def _vectors_for(
    db: AsyncSession, chunk_ids: list[UUID], settings: Settings
) -> dict[UUID, list[float]]:
    identity = embedding_identity(settings)
    if not chunk_ids:
        return {}
    rows = await db.execute(
        select(ChunkEmbedding.chunk_id, ChunkEmbedding.vector).where(
            ChunkEmbedding.chunk_id.in_(chunk_ids),
            ChunkEmbedding.model == identity.model,
            ChunkEmbedding.model_version == identity.version,
            ChunkEmbedding.dimension == identity.dimension,
        )
    )
    return {row[0]: list(row[1]) for row in rows}


async def search(
    db: AsyncSession,
    *,
    filters: RetrievalFilters,
    query: str,
    mode: RetrievalMode = RetrievalMode.HYBRID,
    limit: int = 8,
    token_budget: int | None = None,
    settings: Settings | None = None,
) -> RetrievalResult:
    """Retrieve the best evidence for *query* within the caller's scope."""
    config = settings or get_settings()
    budget = token_budget or config.memory_context_token_budget
    normalized_query = " ".join(query.split()).strip()
    result = RetrievalResult(query=normalized_query, mode=mode.value, budget=budget)
    if not normalized_query:
        result.warnings.append("An empty query cannot be answered from stored evidence.")
        return result

    candidates = await _candidate_chunks(db, filters, config.memory_candidate_limit)
    result.candidate_count = len(candidates)
    if not candidates:
        result.warnings.append("No indexed document content is in scope.")
        return result

    section_ids = {chunk.section_id for chunk, _, _ in candidates if chunk.section_id}
    headings: dict[UUID, str | None] = {}
    source_paths: dict[UUID, str | None] = {}
    if section_ids:
        rows = (
            await db.execute(
                select(
                    DocumentSection.id,
                    DocumentSection.heading,
                    DocumentSection.source_path,
                ).where(DocumentSection.id.in_(section_ids))
            )
        ).all()
        headings = {row[0]: row[1] for row in rows}
        source_paths = {row[0]: row[2] for row in rows}

    query_tokens = _lexical_tokens(normalized_query)
    lexical_raw = _bm25(
        query_tokens, [_lexical_tokens(chunk.content) for chunk, _, _ in candidates]
    )
    lexical_peak = max(lexical_raw, default=0.0)
    lexical_scores = [
        (score / lexical_peak if lexical_peak > 0 else 0.0) for score in lexical_raw
    ]

    semantic_scores: dict[int, float] = {}
    if mode in {RetrievalMode.SEMANTIC, RetrievalMode.HYBRID}:
        try:
            provider = build_embedding_provider(config)
            batch = await provider.embed([normalized_query], input_type="query")
            query_vector = list(batch.vectors[0])
            vectors = await _vectors_for(
                db, [chunk.id for chunk, _, _ in candidates], config
            )
            for index, (chunk, _, _) in enumerate(candidates):
                vector = vectors.get(chunk.id)
                if vector is not None:
                    semantic_scores[index] = max(0.0, _cosine(query_vector, vector))
            if not vectors:
                result.warnings.append(
                    "No vectors match the configured embedding model; lexical results only."
                )
                if mode == RetrievalMode.SEMANTIC:
                    result.mode = RetrievalMode.LEXICAL.value
                    mode = RetrievalMode.LEXICAL
        except Exception as exc:  # noqa: BLE001 - retrieval degrades, never fails the request
            logger.warning(
                "retrieval_embedding_failed", extra={"error_type": type(exc).__name__}
            )
            result.warnings.append(
                "The embedding provider was unavailable; lexical results only."
            )
            result.mode = RetrievalMode.LEXICAL.value
            mode = RetrievalMode.LEXICAL

    weight = config.memory_hybrid_semantic_weight
    scored: list[RetrievedChunk] = []
    for index, (chunk, filename, version) in enumerate(candidates):
        semantic = semantic_scores.get(index)
        lexical = lexical_scores[index] if lexical_scores[index] > 0 else None
        if mode == RetrievalMode.SEMANTIC:
            score = semantic
        elif mode == RetrievalMode.LEXICAL:
            score = lexical
        elif semantic is not None and lexical is not None:
            score = weight * semantic + (1 - weight) * lexical
        elif semantic is not None:
            score = semantic
        else:
            score = lexical
        if score is None or score <= 0:
            continue
        scored.append(
            RetrievedChunk(
                chunk_id=str(chunk.id),
                document_id=str(chunk.document_id),
                filename=filename,
                document_version=version,
                page=chunk.page,
                heading=headings.get(chunk.section_id) if chunk.section_id else None,
                ordinal=chunk.ordinal,
                quote=chunk.content[:600],
                content=chunk.content,
                semantic_score=(round(semantic, 6) if semantic is not None else None),
                lexical_score=(round(lexical, 6) if lexical is not None else None),
                score=score,
                token_estimate=chunk.token_estimate,
                source_path=source_paths.get(chunk.section_id) if chunk.section_id else None,
            )
        )

    # Deduplicate identical text (common when the same handout is attached to
    # two assignments) keeping the higher-scoring instance. The content itself
    # is the key, so no per-process hash randomisation can affect deduplication.
    best_by_hash: dict[str, RetrievedChunk] = {}
    for item in scored:
        current = best_by_hash.get(item.content)
        if current is None or item.score > current.score:
            best_by_hash[item.content] = item
    ordered = sorted(best_by_hash.values(), key=lambda item: item.score, reverse=True)

    used = 0
    selected: list[RetrievedChunk] = []
    for item in ordered:
        if len(selected) >= limit:
            break
        if used + item.token_estimate > budget:
            continue
        selected.append(item)
        used += item.token_estimate
    if not selected and ordered:
        first = ordered[0]
        if budget >= 32:
            allowed = budget * 4
            selected.append(
                RetrievedChunk(
                    chunk_id=first.chunk_id,
                    document_id=first.document_id,
                    filename=first.filename,
                    document_version=first.document_version,
                    page=first.page,
                    heading=first.heading,
                    ordinal=first.ordinal,
                    quote=first.quote,
                    content=first.content[:allowed],
                    semantic_score=first.semantic_score,
                    lexical_score=first.lexical_score,
                    score=first.score,
                    token_estimate=budget,
                    source_path=first.source_path,
                )
            )
            used = budget
            result.warnings.append(
                "The token budget was smaller than one chunk; the top result was truncated."
            )
    result.chunks = selected
    result.used_tokens = used
    return result


async def persist_retrieval(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    user_id: UUID,
    query: str,
    result: RetrievalResult,
    assignment_id: UUID | None = None,
    course_id: UUID | None = None,
    conversation_id: UUID | None = None,
    answer_text: str | None = None,
    grounded: bool = False,
    external_knowledge: bool = False,
    prompt_version: str | None = None,
    model: str | None = None,
    latency_ms: int = 0,
) -> RetrievalQuery:
    trace = RetrievalQuery(
        workspace_id=workspace_id,
        user_id=user_id,
        assignment_id=assignment_id,
        course_id=course_id,
        conversation_id=conversation_id,
        query=query[:4_000],
        mode=result.mode,
        filters_json={
            "course_id": str(course_id) if course_id else None,
            "assignment_id": str(assignment_id) if assignment_id else None,
        },
        # Bounded locators, not a second copy of the corpus. Deletion scrubs
        # these entries in ``purge_document_index``.
        results_json=[chunk.as_dict() for chunk in result.chunks],
        token_budget=result.budget,
        used_tokens=result.used_tokens,
        answer_text=answer_text,
        abstained=result.abstained,
        grounded=grounded,
        external_knowledge=external_knowledge,
        prompt_version=prompt_version,
        model=model,
        latency_ms=latency_ms,
    )
    db.add(trace)
    await db.flush()
    # The trace holds the retrievable locators; the audit row is the compact
    # operational record. Neither stores chunk content.
    await record_audit(
        db,
        user_id=user_id,
        workspace_id=workspace_id,
        event_type=AuditEventType.RETRIEVAL_PERFORMED,
        entity_type="retrieval_query",
        entity_id=trace.id,
        assignment_id=assignment_id,
        metadata={
            "mode": result.mode,
            "candidate_count": result.candidate_count,
            "returned": len(result.chunks),
            "used_tokens": result.used_tokens,
            "abstained": result.abstained,
            "grounded": grounded,
            "external_knowledge": external_knowledge,
        },
    )
    return trace


async def resolve_citation(
    db: AsyncSession, *, chunk_id: UUID, workspace_id: UUID
) -> RetrievedChunk | None:
    """Re-resolve a citation to the row that still exists, or nothing.

    Used by the transparency endpoint and by answer verification. A citation to
    a deleted or foreign chunk resolves to ``None``; it is never reconstructed
    from memory.
    """
    row = (
        await db.execute(
            select(
                DocumentChunk,
                Document.filename,
                DocumentVersion.version,
                DocumentSection.heading,
            )
            .join(Document, Document.id == DocumentChunk.document_id)
            .join(DocumentVersion, DocumentVersion.id == DocumentChunk.document_version_id)
            .outerjoin(DocumentSection, DocumentSection.id == DocumentChunk.section_id)
            .where(
                DocumentChunk.id == chunk_id,
                DocumentChunk.workspace_id == workspace_id,
            )
        )
    ).first()
    if row is None:
        return None
    chunk, filename, version, heading = row
    return RetrievedChunk(
        chunk_id=str(chunk.id),
        document_id=str(chunk.document_id),
        filename=filename,
        document_version=version,
        page=chunk.page,
        heading=heading,
        ordinal=chunk.ordinal,
        quote=chunk.content[:600],
        content=chunk.content,
        semantic_score=None,
        lexical_score=None,
        score=0.0,
        token_estimate=chunk.token_estimate,
        chunker_version=chunk.chunker_version,
    )


async def index_status(
    db: AsyncSession, *, workspace_id: UUID, settings: Settings | None = None
) -> dict[str, Any]:
    """Counts that make an index migration or a partial ingestion visible."""
    config = settings or get_settings()
    identity = embedding_identity(config)
    latest_versions = _latest_version_ids()
    chunk_count = await db.scalar(
        select(func.count(DocumentChunk.id)).where(
            DocumentChunk.workspace_id == workspace_id,
            DocumentChunk.document_version_id.in_(latest_versions),
        )
    )
    document_count = await db.scalar(
        select(func.count(func.distinct(DocumentChunk.document_id))).where(
            DocumentChunk.workspace_id == workspace_id,
            DocumentChunk.document_version_id.in_(latest_versions),
        )
    )
    spaces = await db.execute(
        select(
            ChunkEmbedding.model,
            ChunkEmbedding.model_version,
            ChunkEmbedding.dimension,
            func.count(ChunkEmbedding.id),
        )
        .join(DocumentChunk, DocumentChunk.id == ChunkEmbedding.chunk_id)
        .where(
            DocumentChunk.workspace_id == workspace_id,
            DocumentChunk.document_version_id.in_(latest_versions),
        )
        .group_by(ChunkEmbedding.model, ChunkEmbedding.model_version, ChunkEmbedding.dimension)
    )
    jobs = await db.execute(
        select(DocumentIngestionJob.status, func.count(DocumentIngestionJob.id))
        .join(Document, Document.id == DocumentIngestionJob.document_id)
        .join(Assignment, Assignment.id == Document.assignment_id)
        .where(Assignment.workspace_id == workspace_id)
        .group_by(DocumentIngestionJob.status)
    )
    vector_spaces = [
        {
            "model": row[0],
            "version": row[1],
            "dimension": row[2],
            "count": row[3],
            "current": (
                row[0] == identity.model
                and row[1] == identity.version
                and row[2] == identity.dimension
            ),
        }
        for row in spaces
    ]
    current_embedded = sum(item["count"] for item in vector_spaces if item["current"])
    stale_embedded = sum(item["count"] for item in vector_spaces if not item["current"])
    ingestion_counts: dict[str, int] = {status.value: 0 for status in DocumentIngestionStatus}
    for status, count in jobs:
        ingestion_counts[status] = count
    return {
        "workspace_id": str(workspace_id),
        "embedding_identity": identity.as_dict(),
        "documents_indexed": document_count or 0,
        "chunks": chunk_count or 0,
        "embedded_current": current_embedded,
        "embedded_stale": stale_embedded,
        "chunks_without_current_embedding": max(0, (chunk_count or 0) - current_embedded),
        "vector_spaces": vector_spaces,
        "ingestion": ingestion_counts,
    }
