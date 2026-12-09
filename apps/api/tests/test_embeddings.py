"""Embedding providers: identity, asymmetry, retries and dimension checking.

These tests use ``httpx.MockTransport``, so the real request payloads are
asserted without a network call or a credential.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from app.ai.embeddings import (
    CohereEmbeddingProvider,
    EmbeddingDimensionError,
    EmbeddingUnavailableError,
    MockEmbeddingProvider,
    OllamaEmbeddingProvider,
    OpenAIEmbeddingProvider,
    build_embedding_provider,
    embed_texts,
    embedding_identity,
)
from app.core.config import get_settings


def _settings(**overrides: object):
    return get_settings().model_copy(update=overrides)


def _handler(
    *,
    dimension: int,
    expected_path: str,
    captured: list[dict[str, Any]],
    fail_first: int = 0,
):
    state = {"calls": 0}

    def handle(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        assert request.url.path == expected_path
        payload = json.loads(request.content)
        captured.append(
            {
                "payload": payload,
                "authorization": request.headers.get("authorization"),
            }
        )
        if state["calls"] <= fail_first:
            return httpx.Response(429, json={"error": "slow down"})
        if expected_path.endswith("/api/embed"):
            return httpx.Response(
                200,
                json={
                    "embeddings": [[0.2] * dimension for _ in payload["input"]],
                    "prompt_eval_count": 11,
                },
            )
        if expected_path.endswith("/embed"):
            return httpx.Response(
                200,
                json={
                    "embeddings": {"float": [[0.1] * dimension for _ in payload["texts"]]},
                    "meta": {"billed_units": {"input_tokens": 7}},
                },
            )
        batch = payload.get("input") or payload.get("texts") or []
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [0.3] * dimension}
                    for index, _ in enumerate(batch)
                ],
                "usage": {"prompt_tokens": 5},
            },
        )

    return handle


@pytest.mark.asyncio
async def test_cohere_sends_the_asymmetric_input_type_and_parses_v2() -> None:
    captured: list[dict[str, Any]] = []
    provider = CohereEmbeddingProvider(
        api_key="key",
        model="embed-v4",
        version="v4",
        dimension=8,
        base_url="https://cohere.test/v2",
        timeout_seconds=5,
        max_retries=1,
        cost_per_1k_tokens=0.01,
        transport=httpx.MockTransport(
            _handler(dimension=8, expected_path="/v2/embed", captured=captured)
        ),
    )
    batch = await provider.embed(["document one"], input_type="document")
    assert batch.prompt_tokens == 7
    assert batch.estimated_cost == pytest.approx(0.00007)
    assert captured[0]["payload"]["input_type"] == "search_document"
    assert captured[0]["authorization"] == "Bearer key"
    assert provider.identity.as_dict() == {
        "provider": "cohere",
        "model": "embed-v4",
        "version": "v4",
        "dimension": 8,
    }

    await provider.embed(["question"], input_type="query")
    assert captured[1]["payload"]["input_type"] == "search_query"


@pytest.mark.asyncio
async def test_cohere_retries_a_rate_limit_then_succeeds() -> None:
    captured: list[dict[str, Any]] = []
    provider = CohereEmbeddingProvider(
        api_key="key",
        model="embed-v4",
        version="v4",
        dimension=4,
        base_url="https://cohere.test/v2",
        timeout_seconds=5,
        max_retries=2,
        cost_per_1k_tokens=0,
        transport=httpx.MockTransport(
            _handler(dimension=4, expected_path="/v2/embed", captured=captured, fail_first=1)
        ),
    )
    batch = await provider.embed(["retry me"])
    assert len(batch.vectors) == 1
    assert len(captured) == 2


@pytest.mark.asyncio
async def test_cohere_rejects_a_wrong_dimension() -> None:
    provider = CohereEmbeddingProvider(
        api_key="key",
        model="embed-v4",
        version="v4",
        dimension=8,
        base_url="https://cohere.test/v2",
        timeout_seconds=5,
        max_retries=0,
        cost_per_1k_tokens=0,
        transport=httpx.MockTransport(
            _handler(dimension=4, expected_path="/v2/embed", captured=[])
        ),
    )
    with pytest.raises(EmbeddingDimensionError):
        await provider.embed(["wrong size"])


@pytest.mark.asyncio
async def test_ollama_uses_its_own_endpoint_and_needs_no_key() -> None:
    captured: list[dict[str, Any]] = []
    provider = OllamaEmbeddingProvider(
        model="nomic-embed-text",
        version="v1",
        dimension=6,
        base_url="http://127.0.0.1:11434",
        timeout_seconds=5,
        max_retries=0,
        transport=httpx.MockTransport(
            _handler(dimension=6, expected_path="/api/embed", captured=captured)
        ),
    )
    batch = await provider.embed(["local text"])
    assert batch.prompt_tokens == 11
    assert captured[0]["authorization"] is None
    assert captured[0]["payload"] == {
        "model": "nomic-embed-text",
        "input": ["local text"],
    }


@pytest.mark.asyncio
async def test_openai_payload_still_uses_the_embeddings_endpoint() -> None:
    captured: list[dict[str, Any]] = []
    provider = OpenAIEmbeddingProvider(
        api_key="key",
        model="text-embedding-3-small",
        version="3",
        dimension=5,
        base_url="https://openai.test/v1",
        timeout_seconds=5,
        max_retries=0,
        cost_per_1k_tokens=0,
        transport=httpx.MockTransport(
            _handler(dimension=5, expected_path="/v1/embeddings", captured=captured)
        ),
    )
    batch = await provider.embed(["a", "b"])
    assert len(batch.vectors) == 2
    assert captured[0]["payload"]["input"] == ["a", "b"]


def test_provider_selection_is_explicit_about_credentials() -> None:
    cohere = build_embedding_provider(
        _settings(
            memory_embedding_provider="cohere",
            memory_embedding_api_key="key",
            memory_embedding_model="embed-v4",
        )
    )
    assert isinstance(cohere, CohereEmbeddingProvider)
    assert embedding_identity(
        _settings(memory_embedding_provider="cohere", memory_embedding_model="embed-v4")
    ).provider == "cohere"

    ollama = build_embedding_provider(
        _settings(memory_embedding_provider="ollama", memory_embedding_api_key=None)
    )
    assert isinstance(ollama, OllamaEmbeddingProvider)

    with pytest.raises(EmbeddingUnavailableError):
        build_embedding_provider(
            _settings(
                memory_embedding_provider="cohere",
                memory_embedding_api_key=None,
                llm_api_key=None,
            )
        )


@pytest.mark.asyncio
async def test_batches_preserve_order_and_forward_the_input_type() -> None:
    class Recorder(MockEmbeddingProvider):
        def __init__(self) -> None:
            super().__init__(model="rec", version="1", dimension=8)
            self.seen: list[tuple[list[str], str]] = []

        async def embed(self, texts: list[str], *, input_type: str = "document"):
            self.seen.append((list(texts), input_type))
            return await super().embed(texts)

    provider = Recorder()
    result = await embed_texts(provider, ["one", "two", "three"], batch_size=2, input_type="query")
    assert len(result.vectors) == 3
    assert provider.seen == [(["one", "two"], "query"), (["three"], "query")]
