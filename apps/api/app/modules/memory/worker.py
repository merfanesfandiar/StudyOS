"""Database-backed ingestion worker.

The job table is the queue. A worker claims one row at a time with
``FOR UPDATE SKIP LOCKED`` on PostgreSQL (a plain claim on SQLite), holds a
lease, and commits the claim before doing any slow work. Consequences that
matter operationally:

* two API processes cannot process the same job twice;
* a worker that dies leaves a lease that expires, so the job is retried rather
  than stuck forever;
* retry delay lives on the row (``next_attempt_at``), so a restart does not
  forget it and a burst of failures cannot spin;
* every attempt increments ``attempts``, and exhausting the budget records a
  final FAILED with ``RETRY_EXHAUSTED`` instead of retrying silently forever.

The loop is started from the application lifespan only in queue mode. Tests and
small deployments can keep ``inline`` mode and never start it.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.logging import logger
from app.db.session import SessionFactory
from app.models import Assignment, Document, DocumentIngestionJob
from app.models.enums import DocumentIngestionStatus
from app.modules.memory import ingestion


async def claim_next_job(
    db: AsyncSession, settings: Settings | None = None
) -> DocumentIngestionJob | None:
    """Claim the oldest due job, or return ``None`` when the queue is empty.

    An expired lease on a PROCESSING row is claimable: that is how a crashed
    worker's work is recovered without a separate recovery table.
    """
    config = settings or get_settings()
    now = datetime.now(UTC)
    statement = (
        select(DocumentIngestionJob)
        .where(
            or_(
                and_(
                    DocumentIngestionJob.status == DocumentIngestionStatus.PENDING.value,
                    or_(
                        DocumentIngestionJob.next_attempt_at.is_(None),
                        DocumentIngestionJob.next_attempt_at <= now,
                    ),
                ),
                and_(
                    DocumentIngestionJob.status == DocumentIngestionStatus.PROCESSING.value,
                    DocumentIngestionJob.lease_expires_at.is_not(None),
                    DocumentIngestionJob.lease_expires_at < now,
                ),
            )
        )
        .order_by(
            DocumentIngestionJob.next_attempt_at.asc().nulls_first(),
            DocumentIngestionJob.created_at.asc(),
        )
        .limit(1)
    )
    bind = db.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect and dialect != "sqlite":
        statement = statement.with_for_update(skip_locked=True)
    job = await db.scalar(statement)
    if job is None:
        return None

    ingestion._begin(job)
    job.lease_expires_at = now + timedelta(seconds=config.memory_job_lease_seconds)
    await db.commit()
    await db.refresh(job)
    return job


async def process_claimed_job(
    db: AsyncSession,
    job: DocumentIngestionJob,
    settings: Settings | None = None,
) -> DocumentIngestionJob:
    """Read the source and run one claimed job to a terminal or retry state."""
    config = settings or get_settings()
    document = await db.get(Document, job.document_id)
    if document is None:
        return await _terminal_failure(
            db,
            job=job,
            document_id=job.document_id,
            assignment_id=None,
            reason="The document this job belongs to no longer exists.",
            code=ingestion.FAILURE_UNEXPECTED,
        )
    assignment = await db.get(Assignment, document.assignment_id)
    if assignment is None:
        return await _terminal_failure(
            db,
            job=job,
            document_id=document.id,
            assignment_id=None,
            reason="The assignment this document belongs to no longer exists.",
            code=ingestion.FAILURE_UNEXPECTED,
        )
    actor = await ingestion.actor_for_job(db, job=job, assignment=assignment)

    try:
        raw = await ingestion._read_source(document)
    except AppError as exc:
        return await _retry_or_fail(
            db,
            job=job,
            document=document,
            assignment=assignment,
            actor=actor,
            code=(
                ingestion.FAILURE_STORAGE
                if exc.status_code >= 500
                else ingestion.FAILURE_PARSE
            ),
            reason=exc.message,
            settings=config,
        )
    except Exception as exc:  # noqa: BLE001 - the worker must survive one bad file
        logger.exception("ingestion_source_read_failed", extra={"job_id": str(job.id)})
        return await _retry_or_fail(
            db,
            job=job,
            document=document,
            assignment=assignment,
            actor=actor,
            code=ingestion.FAILURE_STORAGE,
            reason=ingestion._atomic_error_text(exc),
            settings=config,
        )

    if not raw:
        job.status = DocumentIngestionStatus.FAILED.value
        job.failure_code = ingestion.FAILURE_EMPTY
        job.last_error = "The stored document is empty."
        return await ingestion._complete_job(
            db, job=job, document=document, assignment=assignment, user=actor
        )

    try:
        return await ingestion.run_claimed_job(
            db,
            job=job,
            document=document,
            assignment=assignment,
            user=actor,
            raw=raw,
            settings=config,
        )
    except AppError as exc:
        return await _retry_or_fail(
            db,
            job=job,
            document=document,
            assignment=assignment,
            actor=actor,
            code=(
                ingestion.FAILURE_STORAGE
                if exc.status_code >= 500
                else ingestion.FAILURE_PARSE
            ),
            reason=exc.message,
            settings=config,
        )
    except Exception as exc:  # noqa: BLE001 - record, never kill the loop
        logger.exception("ingestion_job_failed", extra={"job_id": str(job.id)})
        return await _retry_or_fail(
            db,
            job=job,
            document=document,
            assignment=assignment,
            actor=actor,
            code=ingestion.FAILURE_UNEXPECTED,
            reason=ingestion._atomic_error_text(exc),
            settings=config,
        )


async def _retry_or_fail(
    db: AsyncSession,
    *,
    job: DocumentIngestionJob,
    document: Document,
    assignment: Assignment,
    actor: Any,
    code: str,
    reason: str,
    settings: Settings,
) -> DocumentIngestionJob:
    exhausted = await ingestion.record_retry(
        db, job=job, failure_code=code, reason=reason, settings=settings
    )
    if not exhausted:
        logger.info(
            "ingestion_retry_scheduled",
            extra={"job_id": str(job.id), "attempt": job.attempts, "error_code": code},
        )
        return job
    logger.warning(
        "ingestion_retry_exhausted", extra={"job_id": str(job.id), "error_code": code}
    )
    return await ingestion._complete_job(
        db, job=job, document=document, assignment=assignment, user=actor
    )


async def _terminal_failure(
    db: AsyncSession,
    *,
    job: DocumentIngestionJob,
    document_id: Any,
    assignment_id: Any,
    reason: str,
    code: str,
) -> DocumentIngestionJob:
    job.status = DocumentIngestionStatus.FAILED.value
    job.failure_code = code
    job.last_error = reason
    job.finished_at = datetime.now(UTC)
    job.lease_expires_at = None
    job.next_attempt_at = None
    await ingestion.record_audit_failure(
        db,
        job=job,
        document_id=document_id,
        assignment_id=assignment_id,
        reason=reason,
    )
    await db.commit()
    await db.refresh(job)
    return job


async def recover_interrupted_jobs(db: AsyncSession) -> int:
    """Requeue PROCESSING rows that have no lease.

    These can only come from a process that died between marking a row
    PROCESSING and writing its lease, or from an older inline implementation.
    The claim query deliberately requires a lease to consider a PROCESSING row,
    so without this sweep such a row would never run again.
    """
    rows = list(
        await db.scalars(
            select(DocumentIngestionJob).where(
                DocumentIngestionJob.status == DocumentIngestionStatus.PROCESSING.value,
                DocumentIngestionJob.lease_expires_at.is_(None),
            )
        )
    )
    for job in rows:
        job.status = DocumentIngestionStatus.PENDING.value
        job.next_attempt_at = datetime.now(UTC)
    if rows:
        await db.commit()
    return len(rows)


async def run_worker_loop(
    stop: asyncio.Event,
    *,
    session_factory: Any = SessionFactory,
    settings: Settings | None = None,
) -> None:
    """Process due jobs until *stop* is set."""
    config = settings or get_settings()
    logger.info("ingestion_worker_started", extra={"mode": config.memory_ingestion_mode})
    while not stop.is_set():
        worked = False
        for _ in range(config.memory_worker_batch):
            try:
                async with session_factory() as db:
                    job = await claim_next_job(db, config)
                    if job is None:
                        break
                    worked = True
                    await process_claimed_job(db, job, config)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one iteration must not stop the worker
                logger.exception("ingestion_worker_iteration_failed")
                break
        if worked:
            continue
        try:
            await asyncio.wait_for(stop.wait(), timeout=config.memory_worker_poll_seconds)
        except TimeoutError:
            pass
    logger.info("ingestion_worker_stopped")
