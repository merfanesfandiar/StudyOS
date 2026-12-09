"""Citation construction and verification.

A citation is a pointer to a stored row, not a sentence the model wrote. The
model returns *indices* into the evidence it was given; those indices are
resolved back to chunks, re-read from the database, and only then rendered. An
index outside the evidence set is dropped and reported. A claim without a valid
citation is labelled ungrounded rather than presented as sourced.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from app.modules.memory.retrieval import RetrievedChunk

#: Page references in prose, used only to warn about a mismatch with the
#: structured citations. This cannot prove a page wrong; it catches the common
#: failure where a model invents a locator in text.
_PAGE_REFERENCE = re.compile(r"\bpages?\s+(\d{1,4})\b", re.IGNORECASE)


class RAGAnswerOutput(BaseModel):
    """The only shape accepted from the answer model."""

    answer: str = Field(min_length=1, max_length=20_000)
    #: 1-based evidence indices. Empty is valid for an abstention.
    citations: list[int] = Field(default_factory=list, max_length=20)
    abstained: bool = False
    external_knowledge: bool = False
    confidence: float = Field(ge=0.0, le=1.0, default=0.5)


@dataclass(frozen=True, slots=True)
class VerifiedAnswer:
    answer: str
    citations: tuple[RetrievedChunk, ...]
    abstained: bool
    grounded: bool
    external_knowledge: bool
    confidence: float | None
    warnings: tuple[str, ...] = field(default_factory=tuple)


def verify_answer(
    output: RAGAnswerOutput,
    evidence: list[RetrievedChunk],
    *,
    external_knowledge_allowed: bool,
) -> VerifiedAnswer:
    """Resolve indices, bound external claims, and label what is ungrounded."""
    warnings: list[str] = []
    valid: list[RetrievedChunk] = []
    seen: set[str] = set()
    invalid: list[int] = []
    for index in output.citations:
        if index < 1 or index > len(evidence):
            invalid.append(index)
            continue
        chunk = evidence[index - 1]
        if chunk.chunk_id in seen:
            continue
        seen.add(chunk.chunk_id)
        valid.append(chunk)
    if invalid:
        warnings.append(
            "The answer cited evidence that was not provided; those citations were removed."
        )

    external = bool(output.external_knowledge)
    if external and not external_knowledge_allowed:
        external = False
        warnings.append(
            "The model claimed outside knowledge, which was not enabled for this request."
        )
    if external:
        warnings.append(
            "The answer includes external knowledge that is not from your documents."
        )

    abstained = output.abstained
    if abstained:
        valid = []
        grounded = False
    else:
        grounded = bool(valid) and not external
        if not valid:
            warnings.append(
                "The answer has no verified citation, so it is shown as an inference, not evidence."
            )
        elif external:
            warnings.append(
                "Citations cover only the document-grounded part; external claims are separate."
            )

        cited_pages = {chunk.page for chunk in valid if chunk.page is not None}
        mentioned = {
            int(match.group(1)) for match in _PAGE_REFERENCE.finditer(output.answer)
        }
        uncited = sorted(mentioned - cited_pages)
        if uncited and cited_pages:
            warnings.append(
                "The answer mentions page "
                + ", ".join(str(page) for page in uncited)
                + " but its citations do not include that page."
            )

    return VerifiedAnswer(
        answer=output.answer.strip(),
        citations=tuple(valid),
        abstained=abstained,
        grounded=grounded,
        external_knowledge=external,
        confidence=output.confidence,
        warnings=tuple(warnings),
    )


def citation_payload(chunk: RetrievedChunk, number: int) -> dict[str, Any]:
    return {
        "number": number,
        "chunk_id": chunk.chunk_id,
        "document_id": chunk.document_id,
        "filename": chunk.filename,
        "document_version": chunk.document_version,
        "page": chunk.page,
        "heading": chunk.heading,
        "source_path": chunk.source_path,
        "ordinal": chunk.ordinal,
        "locator": chunk.locator(),
        "quote": chunk.quote,
        "score": round(chunk.score, 6),
        "semantic_score": chunk.semantic_score,
        "lexical_score": chunk.lexical_score,
    }
