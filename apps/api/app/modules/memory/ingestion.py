"""Document ingestion: validate, parse, chunk, embed, and record the outcome.

The pipeline is deliberately synchronous and explicitly triggered by
``POST /documents/{id}/ingest``. There is no queue worker in this phase, so
pretending an upload is "processing in the background" would be a lie the
operator could not see. The job row records PENDING/PROCESSING/READY/PARTIAL/
UNSUPPORTED/FAILED, the attempt count, the exact reason, and an idempotency key
that makes a repeated request a no-op while the source, parser, chunker and
embedding identity are unchanged.

A failure never erases what succeeded: if chunks were written and the embedding
provider went down, the job is PARTIAL and lexical retrieval still works. That
is more useful and more honest than deleting the index or claiming READY.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.ai.embeddings import (
    build_embedding_provider,
    embed_texts,
    embedding_identity,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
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
    User,
)
from app.models.enums import AuditEventType, DocumentIngestionStatus
from app.modules.analysis.extraction import extract_sections
from app.modules.memory.chunking import CHUNKER_VERSION, chunk_sections
from app.services.events import record_audit
from app.storage import get_storage

#: Bumped when the structure extractor changes in a way that invalidates prior
#: sections. Stored on the version so a mixed index is visible.
EXTRACTION_VERSION = "structure-v1"

#: Failure codes are stable strings, safe to show to an operator and to branch
#: on. They never contain document text.
FAILURE_UNSUPPORTED = "UNSUPPORTED_FORMAT"
FAILURE_NO_TEXT = "NO_EXTRACTABLE_TEXT"
FAILURE_EMPTY = "EMPTY_DOCUMENT"
FAILURE_PARSE = "PARSE_FAILED"
FAILURE_SECURITY = "SECURITY_REJECTED"
FAILURE_EMBEDDING = "EMBEDDING_UNAVAILABLE"
FAILURE_CHUNK_LIMIT = "CHUNK_LIMIT"
FAILURE_STORAGE = "STORAGE_UNAVAILABLE"


def _idempotency_key(
    *,
    sha256: str,
    settings: Settings,
) -> str:
    identity = embedding_identity()
    material = "|".join(
        [
            sha256,
            EXTRACTION_VERSION,
            CHUNKER_VERSION,
            identity.provider,
            identity.model,
            identity.version,
            str(identity.dimension),
            str(settings.memory_chunk_target_chars),
            str(settings.memory_chunk_overlap_chars),
            str(settings.memory_max_chunks_per_document),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:120]


def _atomic_error_text(exc: BaseException) -> str:
    """A short, non-sensitive reason. No file content ever reaches this string."""
    text = str(exc).strip().replace("\n", " ")
    return (text or type(exc).__name__)[:500]


async def ingest_document(
    db: AsyncSession,
    *,
    document: Document,
    assignment: Assignment,
    user: User,
    force: bool = False,
) -> DocumentIngestionJob:
    """Run (or return) the ingestion for one document.

    Idempotent for the same bytes, parser, chunker and embedding identity. A
    failed attempt is retried by calling again, which increments ``attempts``.
    """
    settings = get_settings()
    if not settings.memory_ingestion_enabled:
        raise AppError(
            409, "MEMORY_INGESTION_DISABLED", "Document ingestion is disabled in this deployment."
        )
    storage = get_storage()
    try:
        raw = await run_in_threadpool(storage.read, document.storage_key)
    except FileNotFoundError as exc:
        raise AppError(
            404, "DOCUMENT_CONTENT_NOT_FOUND", "The document content is unavailable."
        ) from exc
    except OSError as exc:
        raise AppError(
            503, "DOCUMENT_CONTENT_UNAVAILABLE", "The document content could not be read."
        ) from exc

    if not raw:
        return await _finish_immediately(
            db,
            document=document,
            assignment=assignment,
            user=user,
            status=DocumentIngestionStatus.FAILED,
            failure_code=FAILURE_EMPTY,
            reason="The stored document is empty.",
        )

    sha256 = hashlib.sha256(raw).hexdigest()
    key = _idempotency_key(sha256=sha256, settings=settings)
    job = await db.scalar(
        select(DocumentIngestionJob).where(
            DocumentIngestionJob.document_id == document.id,
            DocumentIngestionJob.idempotency_key == key,
        )
    )
    reusable = {
        DocumentIngestionStatus.READY.value,
        DocumentIngestionStatus.PARTIAL.value,
        DocumentIngestionStatus.UNSUPPORTED.value,
    }
    if job is not None and not force and job.status in reusable:
        return job

    if job is None:
        job = DocumentIngestionJob(
            document_id=document.id,
            idempotency_key=key,
            status=DocumentIngestionStatus.PROCESSING.value,
            attempts=0,
        )
        db.add(job)
    job.status = DocumentIngestionStatus.PROCESSING.value
    job.attempts += 1
    job.started_at = datetime.now(UTC)
    job.finished_at = None
    job.failure_code = None
    job.last_error = None
    await db.flush()

    identity = embedding_identity()
    job.embedding_model = identity.model
    job.embedding_version = identity.version
    job.embedding_dimension = identity.dimension

    try:
        extraction = extract_sections(document.filename, document.mime_type, raw)
    except ValueError as exc:
        # ``_safe_open_zip`` raises this for an archive-bomb shape. It is a
        # security refusal, not a parser bug, and is recorded as such.
        return await _fail(
            db,
            job=job,
            document=document,
            assignment=assignment,
            user=user,
            failure_code=FAILURE_SECURITY,
            reason=_atomic_error_text(exc),
        )
    except Exception as exc:  # noqa: BLE001 - ingestion must record, never 500
        logger.exception("document_ingestion_parse_failed", extra={"document_id": str(document.id)})
        return await _fail(
            db,
            job=job,
            document=document,
            assignment=assignment,
            user=user,
            failure_code=FAILURE_PARSE,
            reason=_atomic_error_text(exc),
        )

    if extraction.unsupported_reason is not None:
        job.status = DocumentIngestionStatus.UNSUPPORTED.value
        job.failure_code = (
            FAILURE_NO_TEXT if extraction.kind not in {"IMAGE", "ARCHIVE", "UNSUPPORTED"}
            else FAILURE_UNSUPPORTED
        )
        job.last_error = extraction.unsupported_reason
        return await _complete_job(db, job=job, document=document, assignment=assignment, user=user)

    latest = await db.scalar(
        select(DocumentVersion)
        .where(DocumentVersion.document_id == document.id)
        .order_by(DocumentVersion.version.desc())
        .limit(1)
    )
    if (
        latest is not None
        and latest.sha256 == sha256
        and latest.extraction_version == EXTRACTION_VERSION
    ):
        version = latest
    else:
        version = DocumentVersion(
            document_id=document.id,
            version=(latest.version + 1) if latest is not None else 1,
            sha256=sha256,
            size=len(raw),
            mime_type=document.mime_type,
            storage_key=document.storage_key,
            extraction_version=EXTRACTION_VERSION,
        )
        db.add(version)
        await db.flush()
    job.document_version_id = version.id

    # Re-indexing the same version (for example after a chunker change) replaces
    # its derived rows. The source bytes and the version row stay untouched.
    await db.execute(
        delete(DocumentChunk).where(DocumentChunk.document_version_id == version.id)
    )
    await db.execute(
        delete(DocumentSection).where(DocumentSection.document_version_id == version.id)
    )
    await db.flush()

    section_models: dict[int, DocumentSection] = {}
    cursor = 0
    for section in extraction.sections:
        model = DocumentSection(
            document_id=document.id,
            document_version_id=version.id,
            ordinal=section.ordinal,
            heading=(section.heading or None),
            level=section.level,
            page_start=section.page_start,
            page_end=section.page_end,
            char_start=cursor,
            char_end=cursor + len(section.text),
            text=section.text,
        )
        db.add(model)
        section_models[section.ordinal] = model
        cursor += len(section.text) + 2
    await db.flush()

    specs = chunk_sections(
        extraction.sections,
        target_chars=settings.memory_chunk_target_chars,
        overlap_chars=settings.memory_chunk_overlap_chars,
    )
    truncated = len(specs) > settings.memory_max_chunks_per_document
    if truncated:
        specs = specs[: settings.memory_max_chunks_per_document]
    if not specs:
        job.status = DocumentIngestionStatus.UNSUPPORTED.value
        job.failure_code = FAILURE_NO_TEXT
        job.last_error = "No chunk of useful size was produced."
        return await _complete_job(db, job=job, document=document, assignment=assignment, user=user)

    chunks: list[DocumentChunk] = []
    for ordinal, spec in enumerate(specs):
        section_model = section_models.get(spec.section_ordinal)
        chunk = DocumentChunk(
            document_id=document.id,
            document_version_id=version.id,
            section_id=section_model.id if section_model is not None else None,
            workspace_id=assignment.workspace_id,
            course_id=assignment.course_id,
            assignment_id=assignment.id,
            ordinal=ordinal,
            content=spec.text,
            content_hash=hashlib.sha256(spec.text.encode("utf-8")).hexdigest(),
            char_start=spec.char_start,
            char_end=spec.char_end,
            page=spec.page,
            token_estimate=spec.token_estimate,
            chunker_version=CHUNKER_VERSION,
        )
        db.add(chunk)
        chunks.append(chunk)
    await db.flush()

    job.section_count = len(section_models)
    job.chunk_count = len(chunks)
    job.token_estimate = sum(chunk.token_estimate for chunk in chunks)
    job.status = DocumentIngestionStatus.READY.value

    try:
        provider = build_embedding_provider(settings)
        batch = await embed_texts(
            provider,
            [chunk.content for chunk in chunks],
            batch_size=settings.memory_embedding_batch_size,
        )
        for chunk, vector in zip(chunks, batch.vectors, strict=True):
            db.add(
                ChunkEmbedding(
                    chunk_id=chunk.id,
                    model=identity.model,
                    model_version=identity.version,
                    dimension=identity.dimension,
                    vector=vector,
                )
            )
        job.embedded_count = len(batch.vectors)
    except Exception as exc:  # noqa: BLE001 - recorded as PARTIAL, never a 500
        logger.warning(
            "document_embedding_failed",
            extra={"document_id": str(document.id), "error_type": type(exc).__name__},
        )
        job.status = DocumentIngestionStatus.PARTIAL.value
        job.failure_code = FAILURE_EMBEDDING
        job.last_error = _atomic_error_text(exc)
    if truncated:
        job.status = DocumentIngestionStatus.PARTIAL.value
        job.failure_code = FAILURE_CHUNK_LIMIT
        job.last_error = (
            "The document exceeded the configured chunk ceiling; only the first "
            f"{settings.memory_max_chunks_per_document} chunks were indexed."
        )
    return await _complete_job(db, job=job, document=document, assignment=assignment, user=user)


async def _finish_immediately(
    db: AsyncSession,
    *,
    document: Document,
    assignment: Assignment,
    user: User,
    status: DocumentIngestionStatus,
    failure_code: str,
    reason: str,
) -> DocumentIngestionJob:
    job = DocumentIngestionJob(
        document_id=document.id,
        idempotency_key=hashlib.sha256(f"empty:{document.id}".encode()).hexdigest()[:120],
        status=status.value,
        attempts=1,
        failure_code=failure_code,
        last_error=reason,
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
    )
    db.add(job)
    await db.flush()
    return await _complete_job(db, job=job, document=document, assignment=assignment, user=user)


async def _fail(
    db: AsyncSession,
    *,
    job: DocumentIngestionJob,
    document: Document,
    assignment: Assignment,
    user: User,
    failure_code: str,
    reason: str,
) -> DocumentIngestionJob:
    job.status = DocumentIngestionStatus.FAILED.value
    job.failure_code = failure_code
    job.last_error = reason
    return await _complete_job(db, job=job, document=document, assignment=assignment, user=user)


async def _complete_job(
    db: AsyncSession,
    *,
    job: DocumentIngestionJob,
    document: Document,
    assignment: Assignment,
    user: User,
) -> DocumentIngestionJob:
    job.finished_at = datetime.now(UTC)
    await record_audit(
        db,
        user_id=user.id,
        workspace_id=assignment.workspace_id,
        assignment_id=assignment.id,
        event_type=(
            AuditEventType.DOCUMENT_INGESTED
            if job.status
            in {
                DocumentIngestionStatus.READY.value,
                DocumentIngestionStatus.PARTIAL.value,
            }
            else AuditEventType.DOCUMENT_INGESTION_FAILED
        ),
        entity_type="Document",
        entity_id=document.id,
        metadata={
            "status": job.status,
            "failure_code": job.failure_code,
            "chunks": job.chunk_count,
            "embedded": job.embedded_count,
            "embedding_model": job.embedding_model,
            "embedding_version": job.embedding_version,
            "embedding_dimension": job.embedding_dimension,
            "attempts": job.attempts,
        },
    )
    await db.commit()
    await db.refresh(job)
    return job


async def purge_document_index(
    db: AsyncSession,
    *,
    document_id: UUID,
    workspace_id: UUID,
    assignment_id: UUID,
) -> int:
    """Delete derived rows and scrub retrieval traces for one document.

    Deletion propagation is explicit rather than trusted to a cascade alone, so
    it is observable and testable. Retrieval traces are not left pointing at
    content that no longer exists: matching entries are removed from their
    stored locator lists and the answer is invalidated.
    """
    chunk_ids = select(DocumentChunk.id).where(DocumentChunk.document_id == document_id)
    await db.execute(delete(ChunkEmbedding).where(ChunkEmbedding.chunk_id.in_(chunk_ids)))
    await db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document_id))
    await db.execute(delete(DocumentSection).where(DocumentSection.document_id == document_id))
    await db.execute(
        delete(DocumentIngestionJob).where(DocumentIngestionJob.document_id == document_id)
    )
    await db.execute(delete(DocumentVersion).where(DocumentVersion.document_id == document_id))

    traces = list(
        await db.scalars(
            select(RetrievalQuery).where(
                RetrievalQuery.workspace_id == workspace_id,
                RetrievalQuery.assignment_id == assignment_id,
            )
        )
    )
    target = str(document_id)
    for trace in traces:
        kept = [
            entry
            for entry in (trace.results_json or [])
            if str(entry.get("document_id")) != target
        ]
        if len(kept) != len(trace.results_json or []):
            trace.results_json = kept
            trace.answer_text = None
            trace.abstained = True
            trace.grounded = False
            trace.used_tokens = 0
    return 1
