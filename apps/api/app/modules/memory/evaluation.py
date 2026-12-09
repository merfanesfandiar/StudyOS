"""A measured retrieval and answer evaluation harness.

There is no external benchmark here and there is no claim that these numbers
generalise. The fixture set is hand-authored, lives in
``apps/api/evaluation/memory_eval_cases.json``, and is scored against real
chunks produced by the real ingestion, chunking, embedding and retrieval paths.
The point is to make retrieval quality *measurable in this repository* and to
stop the hybrid weight from being an undocumented guess.

Definitions used below are deliberately narrow:

* a retrieved chunk is relevant when its stored text contains a phrase the case
  author marked as the answer-bearing passage;
* ``recall@k`` divides by ``min(relevant passages, k)`` because a case can have
  more relevant passages than ``k`` and recall could otherwise never reach 1;
* ``nDCG@k`` uses binary gains (relevant or not);
* the answer checks read the produced answer and citations, not the model's
  self-reported confidence.

Metrics are computed in process, so a test can assert the arithmetic without a
network call. The CLI report script prints the same values for the report.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.models import User
from app.models.enums import RetrievalMode
from app.modules.memory.rag import RAGResult, answer_question
from app.modules.memory.retrieval import (
    RetrievalFilters,
    RetrievalResult,
    search,
)

FIXTURE_PATH = (
    Path(__file__).resolve().parents[3] / "evaluation" / "memory_eval_cases.json"
)


@dataclass(frozen=True, slots=True)
class EvaluationCase:
    query: str
    relevant_phrases: tuple[str, ...] = ()
    answer_phrase: str | None = None
    should_abstain: bool = False


@dataclass(frozen=True, slots=True)
class CaseOutcome:
    query: str
    retrieval: RetrievalResult
    relevant: tuple[bool, ...]
    recall: float
    reciprocal_rank: float
    ndcg: float


@dataclass(slots=True)
class RetrievalMetrics:
    k: int
    cases: int
    recall_at_k: float
    mrr: float
    ndcg_at_k: float
    outcomes: list[CaseOutcome] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "cases": self.cases,
            "recall_at_k": round(self.recall_at_k, 4),
            "mrr": round(self.mrr, 4),
            "ndcg_at_k": round(self.ndcg_at_k, 4),
        }


@dataclass(slots=True)
class AnswerMetrics:
    cases: int
    answer_accuracy: float
    grounded_rate: float
    citation_precision: float
    abstention_accuracy: float
    outcomes: list[tuple[str, RAGResult, bool]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "cases": self.cases,
            "answer_accuracy": round(self.answer_accuracy, 4),
            "grounded_rate": round(self.grounded_rate, 4),
            "citation_precision": round(self.citation_precision, 4),
            "abstention_accuracy": round(self.abstention_accuracy, 4),
        }


def load_cases(path: Path | None = None) -> list[EvaluationCase]:
    data = json.loads((path or FIXTURE_PATH).read_text(encoding="utf-8"))
    return [
        EvaluationCase(
            query=case["query"],
            relevant_phrases=tuple(case.get("relevant_phrases") or ()),
            answer_phrase=case.get("answer_phrase"),
            should_abstain=bool(case.get("should_abstain")),
        )
        for case in data["cases"]
    ]


def recall_at_k(relevant: list[bool], k: int) -> float:
    total = sum(1 for flag in relevant if flag)
    if total == 0:
        return 1.0
    return min(1.0, sum(1 for flag in relevant[:k] if flag) / min(total, k))


def reciprocal_rank(relevant: list[bool]) -> float:
    for index, flag in enumerate(relevant, start=1):
        if flag:
            return 1.0 / index
    return 0.0


def ndcg_at_k(relevant: list[bool], k: int) -> float:
    gains = [1.0 if flag else 0.0 for flag in relevant[:k]]
    dcg = sum(gain / math.log2(index + 2) for index, gain in enumerate(gains))
    ideal = [1.0] * min(sum(1 for flag in relevant if flag), k)
    idcg = sum(gain / math.log2(index + 2) for index, gain in enumerate(ideal))
    return dcg / idcg if idcg > 0 else 1.0


def _is_relevant(text: str, phrases: tuple[str, ...]) -> bool:
    folded = " ".join(text.lower().split())
    return any(" ".join(phrase.lower().split()) in folded for phrase in phrases)


async def evaluate_retrieval(
    db: AsyncSession,
    *,
    filters: RetrievalFilters,
    cases: list[EvaluationCase] | None = None,
    k: int = 5,
    mode: str | None = None,
    settings: Settings | None = None,
) -> RetrievalMetrics:
    config = settings or get_settings()
    loaded = cases if cases is not None else load_cases()
    scorable = [case for case in loaded if case.relevant_phrases]
    outcomes: list[CaseOutcome] = []
    for case in scorable:
        result = await search(
            db,
            filters=filters,
            query=case.query,
            mode=RetrievalMode(mode) if mode else RetrievalMode.HYBRID,
            limit=k,
            settings=config,
        )
        flags = tuple(
            _is_relevant(chunk.content, case.relevant_phrases) for chunk in result.chunks
        )
        outcomes.append(
            CaseOutcome(
                query=case.query,
                retrieval=result,
                relevant=flags,
                recall=recall_at_k(list(flags), k),
                reciprocal_rank=reciprocal_rank(list(flags)),
                ndcg=ndcg_at_k(list(flags), k),
            )
        )
    count = len(outcomes) or 1
    return RetrievalMetrics(
        k=k,
        cases=len(outcomes),
        recall_at_k=sum(item.recall for item in outcomes) / count,
        mrr=sum(item.reciprocal_rank for item in outcomes) / count,
        ndcg_at_k=sum(item.ndcg for item in outcomes) / count,
        outcomes=outcomes,
    )


async def sweep_weights(
    db: AsyncSession,
    *,
    filters: RetrievalFilters,
    cases: list[EvaluationCase] | None = None,
    k: int = 5,
    weights: tuple[float, ...] = (0.0, 0.25, 0.5, 0.65, 0.75, 1.0),
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Measure each hybrid weight on the same fixture set and same corpus.

    Only the weight changes. A caller that adopts one of these numbers as a
    deployment default must also adopt the caveat that the fixture set is small
    and authored by the same people who wrote retrieval.
    """
    config = settings or get_settings()
    rows: list[dict[str, Any]] = []
    for weight in weights:
        tuned = config.model_copy(update={"memory_hybrid_semantic_weight": weight})
        metrics = await evaluate_retrieval(
            db, filters=filters, cases=cases, k=k, settings=tuned
        )
        rows.append({"weight": weight, **metrics.as_dict()})
    return rows


async def evaluate_answers(
    db: AsyncSession,
    *,
    user: User,
    workspace_id: UUID,
    assignment_id: UUID | None = None,
    course_id: UUID | None = None,
    cases: list[EvaluationCase] | None = None,
    k: int = 5,
    settings: Settings | None = None,
) -> AnswerMetrics:
    """Run the real answer path and score answer text, grounding and citations.

    ``citation_precision`` counts a citation as correct when the cited chunk
    contains the case's answer phrase. An answer with no citations scores zero
    on precision, so a fluent but unsourced answer cannot look good here.
    """
    config = settings or get_settings()
    loaded = cases if cases is not None else load_cases()
    outcomes: list[tuple[str, RAGResult, bool]] = []
    answer_hits = 0
    grounded = 0
    abstention_hits = 0
    citation_hits = 0
    citation_total = 0
    for case in loaded:
        result = await answer_question(
            db,
            user=user,
            workspace_id=workspace_id,
            query=case.query,
            assignment_id=assignment_id,
            course_id=course_id,
            limit=k,
            settings=config,
        )
        abstention_matches = result.abstained is case.should_abstain
        if case.should_abstain:
            # An abstention is only correct if it also carries no citations.
            abstention_matches = abstention_matches and not result.citations
        abstention_hits += int(abstention_matches)
        if not case.should_abstain and result.abstained:
            outcomes.append((case.query, result, abstention_matches))
            continue
        if not case.should_abstain:
            grounded += int(result.grounded)
            phrase = case.answer_phrase
            if phrase:
                answer_hits += int(
                    phrase.lower() in " ".join(result.answer.lower().split())
                )
            for citation in result.citations:
                citation_total += 1
                if phrase:
                    citation_hits += int(
                        phrase.lower() in " ".join(citation.content.lower().split())
                    )
        outcomes.append((case.query, result, abstention_matches))
    answerable = sum(1 for case in loaded if not case.should_abstain) or 1
    return AnswerMetrics(
        cases=len(loaded),
        answer_accuracy=answer_hits / answerable,
        grounded_rate=grounded / answerable,
        citation_precision=(citation_hits / citation_total) if citation_total else 0.0,
        abstention_accuracy=abstention_hits / (len(loaded) or 1),
        outcomes=outcomes,
    )
