"""The evaluation harness: arithmetic is exact, fixture measurements are real.

The corpus is uploaded and ingested through the public HTTP path, so the fixture
documents become real sections, chunks and vectors. The chosen thresholds are
floors, not targets: they fail a regression, they do not claim a benchmark.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from app.models import User
from app.modules.memory.evaluation import (
    FIXTURE_PATH,
    evaluate_answers,
    evaluate_retrieval,
    load_cases,
    ndcg_at_k,
    recall_at_k,
    reciprocal_rank,
    sweep_weights,
)
from app.modules.memory.retrieval import RetrievalFilters
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import register_user


def test_metric_arithmetic_is_the_standard_definition() -> None:
    flags = [False, True, False, True]
    assert recall_at_k(flags, 4) == 1.0
    # Four relevant passages exist in the ranking, but only one is inside the
    # top two, and recall divides by min(relevant, k) = 2.
    assert recall_at_k([False, True, False, True, True, True], 2) == pytest.approx(0.5)
    assert reciprocal_rank(flags) == pytest.approx(0.5)
    # DCG = 1/log2(3) + 1/log2(5); IDCG = 1 + 1/log2(3) for two relevant items.
    expected = (1 / math.log2(3) + 1 / math.log2(5)) / (1 + 1 / math.log2(3))
    assert ndcg_at_k(flags, 4) == pytest.approx(expected)
    assert recall_at_k([], 5) == 1.0


def test_the_fixture_file_is_versioned_and_self_describing() -> None:
    raw = json.loads(Path(FIXTURE_PATH).read_text(encoding="utf-8"))
    assert len(raw["documents"]) == 3
    cases = load_cases()
    assert len(cases) == 7
    assert sum(1 for case in cases if case.should_abstain) == 1
    assert all(case.relevant_phrases for case in cases if not case.should_abstain)


def _fixture_documents() -> list[dict]:
    fixture = json.loads(Path(FIXTURE_PATH).read_text(encoding="utf-8"))
    return list(fixture["documents"])


async def _corpus(client: AsyncClient, email: str = "eval@example.com") -> dict:
    await register_user(client, email)
    course = (
        await client.post("/api/v1/courses", json={"name": "Evaluation", "code": "EVAL1"})
    ).json()
    assignment = (
        await client.post(
            "/api/v1/assignments",
            json={
                "course_id": course["id"],
                "title": "Evaluation corpus",
                "deadline": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
            },
        )
    ).json()
    for document in _fixture_documents():
        upload = await client.post(
            f"/api/v1/assignments/{assignment['id']}/documents",
            files={
                "file": (
                    document["filename"],
                    document["text"].encode(),
                    document["mime"],
                )
            },
        )
        assert upload.status_code == 201, upload.text
        ingest = await client.post(
            f"/api/v1/documents/{upload.json()['id']}/ingest"
        )
        assert ingest.status_code == 200, ingest.text
        assert ingest.json()["status"] == "READY", ingest.json()
    return assignment


@pytest.mark.asyncio
async def test_fixture_retrieval_and_answers_are_measured(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    assignment = await _corpus(client)
    filters = RetrievalFilters(
        workspace_id=UUID(assignment["workspace_id"]),
        assignment_id=UUID(assignment["id"]),
    )
    cases = load_cases()
    retrieval = await evaluate_retrieval(db_session, filters=filters, cases=cases, k=5)
    assert retrieval.cases == 6
    assert retrieval.recall_at_k >= 0.9
    assert retrieval.mrr >= 0.9
    assert retrieval.ndcg_at_k >= 0.9

    user = await db_session.scalar(select(User).where(User.email == "eval@example.com"))
    assert user is not None
    answers = await evaluate_answers(
        db_session,
        user=user,
        workspace_id=UUID(assignment["workspace_id"]),
        assignment_id=UUID(assignment["id"]),
        cases=cases,
        k=5,
    )
    assert answers.cases == 7
    # The mock provider is extractive: it quotes the top chunk and cites [1].
    # These floors therefore measure retrieval and citation plumbing, not a
    # hosted model's language quality.
    assert answers.abstention_accuracy == 1.0
    assert answers.grounded_rate >= 0.9
    assert answers.answer_accuracy >= 0.9
    assert answers.citation_precision >= 0.9


@pytest.mark.asyncio
async def test_weight_sweep_measures_every_candidate_on_the_same_corpus(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    assignment = await _corpus(client, email="eval-sweep@example.com")
    rows = await sweep_weights(
        db_session,
        filters=RetrievalFilters(
            workspace_id=UUID(assignment["workspace_id"]),
            assignment_id=UUID(assignment["id"]),
        ),
        k=5,
    )
    assert [row["weight"] for row in rows] == [0.0, 0.25, 0.5, 0.65, 0.75, 1.0]
    for row in rows:
        assert 0.0 <= row["ndcg_at_k"] <= 1.0
        assert 0.0 <= row["mrr"] <= 1.0
    # Lexical retrieval on this authored corpus is deterministic, so the sweep
    # must not report a meaningless all-equal result if semantic scores are
    # actually present.
    assert any(row["ndcg_at_k"] != rows[0]["ndcg_at_k"] for row in rows[1:])
