"""HTTP surface for academic memory, ingestion, retrieval and citations.

Authorization is resolved before any service call: the document/assignment
lookups join workspace membership, and every memory query is additionally
keyed by the caller's user id. The router never accepts a workspace id from the
client for a read or write, so a forged id has nothing to attach to.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.embeddings import embedding_identity
from app.core.config import get_settings
from app.core.dependencies import (
    get_current_user,
    get_current_workspace,
    get_owned_course,
    get_owned_document,
)
from app.core.errors import AppError
from app.db.session import get_db
from app.models import (
    AcademicMemory,
    ChunkEmbedding,
    DocumentChunk,
    DocumentIngestionJob,
    DocumentSection,
    RetrievalQuery,
    User,
    Workspace,
)
from app.models.enums import MemoryCategory, MemoryScope
from app.modules.assignments.service import load_owned_assignment
from app.modules.memory import service
from app.modules.memory.citations import citation_payload
from app.modules.memory.ingestion import enqueue_ingestion, ingest_document
from app.modules.memory.rag import answer_question
from app.modules.memory.retrieval import (
    RetrievalFilters,
    index_status,
    persist_retrieval,
    resolve_citation,
    search,
)
from app.modules.memory.schemas import (
    AnswerRequest,
    AnswerResponse,
    ChunkListResponse,
    ChunkResponse,
    Citation,
    CitationDetail,
    IndexStatusResponse,
    IngestionResponse,
    IngestRequest,
    MemoryCreateRequest,
    MemoryListResponse,
    MemoryResponse,
    MemoryReviewRequest,
    MemoryUpdateRequest,
    PruneResponse,
    RetrievalHistoryItem,
    RetrievalHit,
    RetrievalRequest,
    RetrievalResponse,
)
from app.schemas.common import PageParams, error_responses

Db = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
CurrentWorkspace = Annotated[Workspace, Depends(get_current_workspace)]

router = APIRouter(tags=["Academic Memory"])


def _memory(memory: AcademicMemory, warnings: list[str] | None = None) -> MemoryResponse:
    payload = service.memory_response_dict(memory)
    if warnings:
        payload["warnings"] = list(payload["warnings"]) + warnings
    return MemoryResponse.model_validate(payload)


def _ingestion(job: DocumentIngestionJob) -> IngestionResponse:
    return IngestionResponse(
        id=str(job.id),
        document_id=str(job.document_id),
        document_version_id=(
            str(job.document_version_id) if job.document_version_id else None
        ),
        status=job.status,
        attempts=job.attempts,
        failure_code=job.failure_code,
        last_error=job.last_error,
        warning=job.warning,
        section_count=job.section_count,
        chunk_count=job.chunk_count,
        embedded_count=job.embedded_count,
        token_estimate=job.token_estimate,
        embedding_model=job.embedding_model,
        embedding_version=job.embedding_version,
        embedding_dimension=job.embedding_dimension,
        started_at=job.started_at,
        finished_at=job.finished_at,
        next_attempt_at=job.next_attempt_at,
        created_at=job.created_at,
    )


def _check_workspace(entity_workspace_id: UUID, workspace: Workspace) -> None:
    if entity_workspace_id != workspace.id:
        # The same 404 as a genuinely missing row: a user who belongs to more
        # than one workspace should not learn about one from the other's id.
        raise AppError(404, "MEMORY_SCOPE_NOT_FOUND", "That course or assignment was not found.")


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------


@router.get(
    "/api/v1/memory",
    response_model=MemoryListResponse,
    summary="List the caller's memory entries",
    responses=error_responses(404, 422),
)
async def list_memories(
    user: CurrentUser,
    workspace: CurrentWorkspace,
    db: Db,
    category: MemoryCategory | None = Query(default=None),
    scope: MemoryScope | None = Query(default=None),
    assignment_id: UUID | None = Query(default=None),
    course_id: UUID | None = Query(default=None),
    include_expired: bool = Query(default=False),
    params: Annotated[PageParams, Query()] = PageParams(),
) -> MemoryListResponse:
    if assignment_id is not None:
        assignment = await load_owned_assignment(assignment_id, user.id, db)
        _check_workspace(assignment.workspace_id, workspace)
    if course_id is not None:
        course = await get_owned_course(course_id, user, db)
        _check_workspace(course.workspace_id, workspace)
    page = await service.list_memories(
        db,
        workspace_id=workspace.id,
        user_id=user.id,
        category=category,
        scope=scope,
        assignment_id=assignment_id,
        course_id=course_id,
        include_expired=include_expired,
        page=params.page,
        page_size=params.page_size,
    )
    return MemoryListResponse(
        items=[_memory(item) for item in page.items],
        total=page.total,
        page=params.page,
        page_size=params.page_size,
    )


@router.post(
    "/api/v1/memory",
    response_model=MemoryResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record a memory entry under the category policy",
    responses=error_responses(404, 422),
)
async def create_memory(
    body: MemoryCreateRequest,
    user: CurrentUser,
    workspace: CurrentWorkspace,
    db: Db,
) -> MemoryResponse:
    course_id = None
    assignment_id = None
    if body.course_id is not None:
        course = await get_owned_course(body.course_id, user, db)
        _check_workspace(course.workspace_id, workspace)
        course_id = course.id
    if body.assignment_id is not None:
        assignment = await load_owned_assignment(body.assignment_id, user.id, db)
        _check_workspace(assignment.workspace_id, workspace)
        assignment_id = assignment.id
        course_id = course_id or assignment.course_id
    memory, warnings = await service.create_memory(
        db,
        user=user,
        workspace_id=workspace.id,
        payload=body,
        course_id=course_id,
        assignment_id=assignment_id,
    )
    await db.commit()
    await db.refresh(memory)
    return _memory(memory, warnings)


@router.get(
    "/api/v1/memory/{memory_id}",
    response_model=MemoryResponse,
    summary="Read one memory entry",
    responses=error_responses(404),
)
async def get_memory(
    memory_id: UUID,
    user: CurrentUser,
    workspace: CurrentWorkspace,
    db: Db,
) -> MemoryResponse:
    memory = await service.get_memory(
        db, memory_id=memory_id, workspace_id=workspace.id, user_id=user.id
    )
    return _memory(memory)


@router.patch(
    "/api/v1/memory/{memory_id}",
    response_model=MemoryResponse,
    summary="Edit a memory entry; a model-written entry returns to review",
    responses=error_responses(404, 409, 422),
)
async def update_memory(
    memory_id: UUID,
    body: MemoryUpdateRequest,
    user: CurrentUser,
    workspace: CurrentWorkspace,
    db: Db,
) -> MemoryResponse:
    memory = await service.get_memory(
        db, memory_id=memory_id, workspace_id=workspace.id, user_id=user.id
    )
    updated, warnings = await service.update_memory(
        db, memory=memory, payload=body, user=user
    )
    await db.commit()
    await db.refresh(updated)
    return _memory(updated, warnings)


@router.post(
    "/api/v1/memory/{memory_id}/review",
    response_model=MemoryResponse,
    summary="Approve or reject a pending memory entry",
    responses=error_responses(404, 409),
)
async def review_memory(
    memory_id: UUID,
    body: MemoryReviewRequest,
    user: CurrentUser,
    workspace: CurrentWorkspace,
    db: Db,
) -> MemoryResponse:
    memory = await service.get_memory(
        db, memory_id=memory_id, workspace_id=workspace.id, user_id=user.id
    )
    reviewed = await service.review_memory(
        db, memory=memory, status=body.status, user=user
    )
    await db.commit()
    await db.refresh(reviewed)
    return _memory(reviewed)


@router.delete(
    "/api/v1/memory/{memory_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    summary="Delete a memory entry",
    responses=error_responses(404),
)
async def delete_memory(
    memory_id: UUID,
    user: CurrentUser,
    workspace: CurrentWorkspace,
    db: Db,
) -> None:
    memory = await service.get_memory(
        db, memory_id=memory_id, workspace_id=workspace.id, user_id=user.id
    )
    await service.delete_memory(db, memory=memory, user=user)
    await db.commit()


@router.post(
    "/api/v1/memory/prune",
    response_model=PruneResponse,
    summary="Delete expired memory entries for the caller",
)
async def prune_memory(
    user: CurrentUser,
    workspace: CurrentWorkspace,
    db: Db,
) -> PruneResponse:
    removed = await service.prune_expired(db, workspace_id=workspace.id, user_id=user.id)
    await db.commit()
    return PruneResponse(removed=removed)


# ---------------------------------------------------------------------------
# Ingestion and index inspection
# ---------------------------------------------------------------------------


@router.post(
    "/api/v1/documents/{document_id}/ingest",
    response_model=IngestionResponse,
    summary="Parse, chunk and embed one document (idempotent)",
    responses=error_responses(404, 409, 422),
)
async def ingest(
    document_id: UUID,
    user: CurrentUser,
    db: Db,
    response: Response,
    body: IngestRequest | None = None,
) -> IngestionResponse:
    document = await get_owned_document(document_id, user, db)
    assignment = await load_owned_assignment(document.assignment_id, user.id, db)
    settings = get_settings()
    if settings.memory_ingestion_mode == "queue":
        job = await enqueue_ingestion(
            db,
            document=document,
            assignment=assignment,
            user=user,
            force=bool(body.force) if body else False,
        )
        # 202 means "accepted, not finished". The job status says whether a
        # worker still has to run; a reusable finished job is returned as 200.
        if job.status in {"PENDING", "PROCESSING"}:
            response.status_code = 202
    else:
        job = await ingest_document(
            db,
            document=document,
            assignment=assignment,
            user=user,
            force=bool(body.force) if body else False,
        )
    return _ingestion(job)


@router.get(
    "/api/v1/documents/{document_id}/ingestion",
    response_model=list[IngestionResponse],
    summary="Ingestion attempts for one document, newest first",
    responses=error_responses(404),
)
async def ingestion_history(
    document_id: UUID,
    user: CurrentUser,
    db: Db,
    limit: int = Query(default=10, ge=1, le=50),
) -> list[IngestionResponse]:
    document = await get_owned_document(document_id, user, db)
    rows = list(
        await db.scalars(
            select(DocumentIngestionJob)
            .where(DocumentIngestionJob.document_id == document.id)
            .order_by(DocumentIngestionJob.created_at.desc())
            .limit(limit)
        )
    )
    return [_ingestion(row) for row in rows]


@router.get(
    "/api/v1/documents/{document_id}/chunks",
    response_model=ChunkListResponse,
    summary="Inspect the stored chunks and their locations",
    responses=error_responses(404),
)
async def list_chunks(
    document_id: UUID,
    user: CurrentUser,
    db: Db,
    params: Annotated[PageParams, Query()] = PageParams(),
) -> ChunkListResponse:
    document = await get_owned_document(document_id, user, db)
    total = await db.scalar(
        select(func.count(DocumentChunk.id)).where(DocumentChunk.document_id == document.id)
    )
    rows = (
        await db.execute(
            select(
                DocumentChunk,
                DocumentSection.ordinal,
                DocumentSection.heading,
                DocumentSection.source_path,
            )
            .outerjoin(DocumentSection, DocumentSection.id == DocumentChunk.section_id)
            .where(DocumentChunk.document_id == document.id)
            .order_by(DocumentChunk.ordinal)
            .offset(params.offset)
            .limit(params.limit)
        )
    ).all()
    identity = embedding_identity()
    embedded_ids = set(
        await db.scalars(
            select(ChunkEmbedding.chunk_id)
            .join(DocumentChunk, DocumentChunk.id == ChunkEmbedding.chunk_id)
            .where(
                DocumentChunk.document_id == document.id,
                ChunkEmbedding.model == identity.model,
                ChunkEmbedding.model_version == identity.version,
                ChunkEmbedding.dimension == identity.dimension,
            )
        )
    )
    return ChunkListResponse(
        items=[
            ChunkResponse(
                id=str(chunk.id),
                ordinal=chunk.ordinal,
                section_ordinal=section_ordinal,
                heading=heading,
                source_path=source_path,
                page=chunk.page,
                char_start=chunk.char_start,
                char_end=chunk.char_end,
                token_estimate=chunk.token_estimate,
                chunker_version=chunk.chunker_version,
                content=chunk.content,
                embedded=chunk.id in embedded_ids,
            )
            for chunk, section_ordinal, heading, source_path in rows
        ],
        total=total or 0,
    )


# ---------------------------------------------------------------------------
# Retrieval, answers and citations
# ---------------------------------------------------------------------------


@router.post(
    "/api/v1/assignments/{assignment_id}/retrieval/search",
    response_model=RetrievalResponse,
    summary="Hybrid semantic + lexical retrieval scoped to one assignment",
    responses=error_responses(404, 422),
)
async def retrieval_search(
    assignment_id: UUID,
    body: RetrievalRequest,
    user: CurrentUser,
    db: Db,
) -> RetrievalResponse:
    assignment = await load_owned_assignment(assignment_id, user.id, db)
    result = await search(
        db,
        filters=RetrievalFilters(
            workspace_id=assignment.workspace_id,
            course_id=assignment.course_id,
            assignment_id=assignment.id,
            document_ids=tuple(body.document_ids),
        ),
        query=body.query,
        mode=body.mode,
        limit=body.limit,
        token_budget=body.token_budget,
    )
    trace = await persist_retrieval(
        db,
        workspace_id=assignment.workspace_id,
        user_id=user.id,
        query=body.query,
        result=result,
        assignment_id=assignment.id,
        course_id=assignment.course_id,
    )
    await db.commit()
    return RetrievalResponse(
        query_id=str(trace.id),
        query=result.query,
        mode=result.mode,
        abstained=result.abstained,
        candidate_count=result.candidate_count,
        used_tokens=result.used_tokens,
        budget=result.budget,
        warnings=result.warnings,
        results=[RetrievalHit.model_validate(item.as_dict()) for item in result.chunks],
    )


@router.post(
    "/api/v1/assignments/{assignment_id}/retrieval/answer",
    response_model=AnswerResponse,
    summary="Answer from stored evidence, with verified citations or an abstention",
    responses=error_responses(404, 422),
)
async def retrieval_answer(
    assignment_id: UUID,
    body: AnswerRequest,
    user: CurrentUser,
    db: Db,
) -> AnswerResponse:
    assignment = await load_owned_assignment(assignment_id, user.id, db)
    result = await answer_question(
        db,
        user=user,
        workspace_id=assignment.workspace_id,
        query=body.query,
        assignment_id=assignment.id,
        course_id=assignment.course_id,
        conversation_id=body.conversation_id,
        document_ids=tuple(body.document_ids),
        mode=body.mode,
        limit=body.limit,
        token_budget=body.token_budget,
        include_external_knowledge=body.include_external_knowledge,
    )
    return AnswerResponse(
        query_id=result.query_id,
        query=result.query,
        answer=result.answer,
        citations=[
            Citation.model_validate(citation_payload(chunk, number))
            for number, chunk in enumerate(result.citations, start=1)
        ],
        abstained=result.abstained,
        grounded=result.grounded,
        external_knowledge=result.external_knowledge,
        confidence=result.confidence,
        warnings=result.warnings,
        used_tokens=result.used_tokens,
        budget=result.budget,
        model=result.model,
        prompt_version=result.prompt_version,
        latency_ms=result.latency_ms,
    )


@router.get(
    "/api/v1/assignments/{assignment_id}/retrieval/history",
    response_model=list[RetrievalHistoryItem],
    summary="Prior retrieval and answer requests for one assignment",
    responses=error_responses(404),
)
async def retrieval_history(
    assignment_id: UUID,
    user: CurrentUser,
    db: Db,
    limit: int = Query(default=20, ge=1, le=100),
) -> list[RetrievalHistoryItem]:
    assignment = await load_owned_assignment(assignment_id, user.id, db)
    rows = list(
        await db.scalars(
            select(RetrievalQuery)
            .where(
                RetrievalQuery.workspace_id == assignment.workspace_id,
                RetrievalQuery.assignment_id == assignment.id,
            )
            .order_by(RetrievalQuery.created_at.desc())
            .limit(limit)
        )
    )
    return [
        RetrievalHistoryItem(
            id=str(row.id),
            query=row.query,
            mode=row.mode,
            abstained=row.abstained,
            grounded=row.grounded,
            external_knowledge=row.external_knowledge,
            used_tokens=row.used_tokens,
            token_budget=row.token_budget,
            answer_text=row.answer_text,
            model=row.model,
            created_at=row.created_at,
            citations=row.results_json or [],
        )
        for row in rows
    ]


@router.get(
    "/api/v1/retrieval/citations/{chunk_id}",
    response_model=CitationDetail,
    summary="Resolve a citation to the stored chunk it points at",
    responses=error_responses(404),
)
async def citation_detail(
    chunk_id: UUID,
    user: CurrentUser,
    workspace: CurrentWorkspace,
    db: Db,
) -> CitationDetail:
    chunk = await resolve_citation(db, chunk_id=chunk_id, workspace_id=workspace.id)
    if chunk is None:
        raise AppError(
            404,
            "CITATION_NOT_FOUND",
            "That citation no longer resolves to stored content.",
        )
    return CitationDetail(
        chunk_id=chunk.chunk_id,
        document_id=chunk.document_id,
        filename=chunk.filename,
        document_version=chunk.document_version,
        page=chunk.page,
        heading=chunk.heading,
        source_path=chunk.source_path,
        ordinal=chunk.ordinal,
        locator=chunk.locator(),
        content=chunk.content,
        chunker_version=chunk.chunker_version,
        download_url=f"/api/v1/documents/{chunk.document_id}/download",
    )


@router.get(
    "/api/v1/retrieval/index-status",
    response_model=IndexStatusResponse,
    summary="Counts and vector-space identity for the current workspace",
)
async def retrieval_index_status(
    user: CurrentUser,
    workspace: CurrentWorkspace,
    db: Db,
) -> IndexStatusResponse:
    status_payload = await index_status(db, workspace_id=workspace.id)
    return IndexStatusResponse.model_validate(status_payload)
