"""Provider-neutral embeddings for academic retrieval.

Two rules shape this module:

* **The application never assumes a vector dimension or a vendor.** Every
  embedding row records the provider, model, version and dimension that produced
  it, and retrieval only compares vectors whose identity matches the deployment's
  current configuration. A model change therefore leaves old vectors readable
  (and visibly stale) instead of silently producing nonsense cosine scores
  between two incompatible spaces.

* **Failure is a state, not an exception at the call site.** Ingestion can
  succeed without embeddings and still support lexical retrieval, so batch
  failures are surfaced as a typed error the ingestion job records as
  ``PARTIAL``. The mock provider makes the whole pipeline testable offline; the
  OpenAI-compatible provider is real HTTP with bounded retries.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Final

import httpx

from app.core.config import Settings, get_settings

#: Word and character n-grams. Both are hashed into the vector so a query and a
#: chunk that share vocabulary and morphology land near each other. The mock is
#: a deterministic feature-hashing embedder, not a learned semantic model: it
#: exists so the pipeline is exercised end to end with no credentials, and its
#: limits are documented rather than papered over.
_WORD: Final = re.compile(r"[a-z0-9]+")
_CYRILLIC_OR_OTHER: Final = re.compile(r"\w+", re.UNICODE)


class EmbeddingError(Exception):
    """Base class for embedding failures with a stable code."""

    code = "EMBEDDING_ERROR"

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class EmbeddingUnavailableError(EmbeddingError):
    code = "EMBEDDING_UNAVAILABLE"


class EmbeddingDimensionError(EmbeddingError):
    code = "EMBEDDING_DIMENSION_MISMATCH"


@dataclass(frozen=True, slots=True)
class EmbeddingIdentity:
    """The compatibility key of one embedding space.

    Stored on every chunk vector. Two vectors may be compared only when all four
    fields agree; this is the invariant the index migration path relies on.
    """

    provider: str
    model: str
    version: str
    dimension: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "version": self.version,
            "dimension": self.dimension,
        }


@dataclass(frozen=True, slots=True)
class EmbeddingBatch:
    vectors: tuple[tuple[float, ...], ...]
    model: str
    prompt_tokens: int = 0
    estimated_cost: float | None = None


class EmbeddingProvider(ABC):
    """One configured embedding endpoint."""

    name: str = "unknown"

    @property
    @abstractmethod
    def identity(self) -> EmbeddingIdentity:
        raise NotImplementedError

    @abstractmethod
    async def embed(self, texts: list[str], *, input_type: str = "document") -> EmbeddingBatch:
        """Embed *texts*. ``input_type`` is ``document`` or ``query``.

        Asymmetric models need to know which side of the search they are
        embedding; symmetric ones ignore it. The default keeps document
        ingestion honest even for callers that forget to pass it.
        """
        raise NotImplementedError


def _normalize(vector: list[float]) -> tuple[float, ...]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return tuple(vector)
    return tuple(value / norm for value in vector)


def _tokens(text: str) -> list[str]:
    lowered = text.lower()
    words = _WORD.findall(lowered)
    if not words:
        # Non-Latin scripts and symbol-heavy text still deserve a signal.
        words = _CYRILLIC_OR_OTHER.findall(lowered)
    bigrams = [f"{a}_{b}" for a, b in zip(words, words[1:], strict=False)]
    return words + bigrams


def _bucket(token: str, dimension: int) -> tuple[int, float]:
    digest = hashlib.sha256(token.encode("utf-8")).digest()
    index = int.from_bytes(digest[:4], "big") % dimension
    sign = 1.0 if digest[4] & 1 else -1.0
    # Sublinear term frequency is applied by the caller; the sign prevents
    # collisions from systematically inflating similarity.
    return index, sign


class MockEmbeddingProvider(EmbeddingProvider):
    """Deterministic feature hashing. No network, no credentials.

    It is *not* a semantic model: synonyms that share no characters are far
    apart. It is useful because it makes hybrid retrieval, batching, dimension
    checks, indexing and citation assembly reproducible in CI, and because a
    deployment with no embedding budget still gets lexical retrieval plus a
    stable pipeline rather than a hard failure.
    """

    name = "mock"

    def __init__(self, model: str, version: str, dimension: int) -> None:
        if dimension < 8:
            raise EmbeddingDimensionError("Embedding dimension must be at least 8.")
        self.model = model
        self.version = version
        self.dimension = dimension

    @property
    def identity(self) -> EmbeddingIdentity:
        return EmbeddingIdentity(self.name, self.model, self.version, self.dimension)

    async def embed(self, texts: list[str], *, input_type: str = "document") -> EmbeddingBatch:
        vectors: list[tuple[float, ...]] = []
        prompt_tokens = 0
        for text in texts:
            counts: dict[str, int] = {}
            for token in _tokens(text):
                counts[token] = counts.get(token, 0) + 1
            prompt_tokens += max(1, len(text) // 4)
            vector = [0.0] * self.dimension
            for token, count in counts.items():
                index, sign = _bucket(token, self.dimension)
                vector[index] += sign * (1.0 + math.log(count))
            vectors.append(_normalize(vector))
        return EmbeddingBatch(vectors=tuple(vectors), model=self.model, prompt_tokens=prompt_tokens)


class OpenAIEmbeddingProvider(EmbeddingProvider):
    """An OpenAI-compatible ``/embeddings`` endpoint with bounded retries."""

    name = "openai"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        version: str,
        dimension: int,
        base_url: str,
        timeout_seconds: float,
        max_retries: int,
        cost_per_1k_tokens: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.version = version
        self.dimension = dimension
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.cost_per_1k_tokens = cost_per_1k_tokens
        #: Tests inject a mock transport; production passes ``None``.
        self.transport = transport

    @property
    def identity(self) -> EmbeddingIdentity:
        return EmbeddingIdentity(self.name, self.model, self.version, self.dimension)

    async def embed(self, texts: list[str], *, input_type: str = "document") -> EmbeddingBatch:
        payload: dict[str, Any] = {"model": self.model, "input": texts}
        # ``dimensions`` is supported by the text-embedding-3 family; older
        # models reject it, so it is only sent when the deployment configured a
        # non-default size.
        if self.dimension:
            payload["dimensions"] = self.dimension
        last_error: Exception | None = None
        async with httpx.AsyncClient(
            timeout=self.timeout_seconds, transport=self.transport
        ) as client:
            for attempt in range(self.max_retries + 1):
                try:
                    response = await client.post(
                        f"{self.base_url}/embeddings",
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        json=payload,
                    )
                    if response.status_code >= 500 or response.status_code == 429:
                        raise EmbeddingUnavailableError(
                            "The embedding provider is temporarily unavailable.",
                            {"status": response.status_code},
                        )
                    if response.status_code >= 400:
                        raise EmbeddingError(
                            "The embedding provider rejected the request.",
                            {"status": response.status_code, "body": response.text[:300]},
                        )
                    data = response.json()
                    rows = sorted(data.get("data", []), key=lambda row: row.get("index", 0))
                    vectors: list[tuple[float, ...]] = []
                    for row in rows:
                        vector = row.get("embedding") or []
                        if len(vector) != self.dimension:
                            raise EmbeddingDimensionError(
                                "The provider returned a vector of the wrong size.",
                                {"expected": self.dimension, "received": len(vector)},
                            )
                        vectors.append(_normalize([float(value) for value in vector]))
                    if len(vectors) != len(texts):
                        raise EmbeddingError(
                            "The provider returned the wrong number of vectors.",
                            {"expected": len(texts), "received": len(vectors)},
                        )
                    usage = data.get("usage") or {}
                    prompt_tokens = int(usage.get("prompt_tokens") or 0)
                    cost = (
                        round(prompt_tokens / 1000 * self.cost_per_1k_tokens, 6)
                        if self.cost_per_1k_tokens
                        else None
                    )
                    return EmbeddingBatch(
                        vectors=tuple(vectors),
                        model=self.model,
                        prompt_tokens=prompt_tokens,
                        estimated_cost=cost,
                    )
                except EmbeddingError as exc:
                    last_error = exc
                    # A 4xx is a request problem; retrying cannot fix it.
                    if exc.code != "EMBEDDING_UNAVAILABLE":
                        raise
                except (httpx.HTTPError, ValueError) as exc:
                    last_error = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(min(2.0, 0.25 * (2**attempt)))
        raise EmbeddingUnavailableError(
            "The embedding provider could not be reached.",
            {"reason": type(last_error).__name__ if last_error else "unknown"},
        )


class CohereEmbeddingProvider(EmbeddingProvider):
    """Cohere's v2 ``/embed`` endpoint.

    Cohere's v2 API is asymmetric: the same text is embedded differently as a
    document and as a query, so ``input_type`` is not cosmetic here. The
    response shape differs between v1 (a bare list) and v2 (nested under
    ``embeddings.float``); both are accepted and validated against the
    configured dimension.
    """

    name = "cohere"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        version: str,
        dimension: int,
        base_url: str,
        timeout_seconds: float,
        max_retries: int,
        cost_per_1k_tokens: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.version = version
        self.dimension = dimension
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.cost_per_1k_tokens = cost_per_1k_tokens
        self.transport = transport

    @property
    def identity(self) -> EmbeddingIdentity:
        return EmbeddingIdentity(self.name, self.model, self.version, self.dimension)

    async def embed(self, texts: list[str], *, input_type: str = "document") -> EmbeddingBatch:
        payload: dict[str, Any] = {
            "model": self.model,
            "texts": texts,
            "input_type": "search_query" if input_type == "query" else "search_document",
            "embedding_types": ["float"],
        }
        last_error: Exception | None = None
        async with httpx.AsyncClient(
            timeout=self.timeout_seconds, transport=self.transport
        ) as client:
            for attempt in range(self.max_retries + 1):
                try:
                    response = await client.post(
                        f"{self.base_url}/embed",
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        json=payload,
                    )
                    if response.status_code >= 500 or response.status_code == 429:
                        raise EmbeddingUnavailableError(
                            "The embedding provider is temporarily unavailable.",
                            {"status": response.status_code},
                        )
                    if response.status_code >= 400:
                        raise EmbeddingError(
                            "The embedding provider rejected the request.",
                            {"status": response.status_code, "body": response.text[:300]},
                        )
                    data = response.json()
                    embeddings = data.get("embeddings")
                    if isinstance(embeddings, dict):
                        embeddings = embeddings.get("float")
                    rows = embeddings or []
                    vectors: list[tuple[float, ...]] = []
                    for row in rows:
                        if len(row) != self.dimension:
                            raise EmbeddingDimensionError(
                                "The provider returned a vector of the wrong size.",
                                {"expected": self.dimension, "received": len(row)},
                            )
                        vectors.append(_normalize([float(value) for value in row]))
                    if len(vectors) != len(texts):
                        raise EmbeddingError(
                            "The provider returned the wrong number of vectors.",
                            {"expected": len(texts), "received": len(vectors)},
                        )
                    usage = (data.get("meta") or {}).get("billed_units") or {}
                    prompt_tokens = int(usage.get("input_tokens") or 0)
                    cost = (
                        round(prompt_tokens / 1000 * self.cost_per_1k_tokens, 6)
                        if self.cost_per_1k_tokens
                        else None
                    )
                    return EmbeddingBatch(
                        vectors=tuple(vectors),
                        model=self.model,
                        prompt_tokens=prompt_tokens,
                        estimated_cost=cost,
                    )
                except EmbeddingError as exc:
                    last_error = exc
                    if exc.code != "EMBEDDING_UNAVAILABLE":
                        raise
                except (httpx.HTTPError, ValueError, TypeError) as exc:
                    last_error = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(min(2.0, 0.25 * (2**attempt)))
        raise EmbeddingUnavailableError(
            "The embedding provider could not be reached.",
            {"reason": type(last_error).__name__ if last_error else "unknown"},
        )


class OllamaEmbeddingProvider(EmbeddingProvider):
    """A local Ollama server's ``/api/embed`` endpoint.

    Useful where document text must not leave the deployment and no hosted
    embedding budget exists. No API key is required, and the dimension must
    still match the configured identity exactly.
    """

    name = "ollama"

    def __init__(
        self,
        *,
        model: str,
        version: str,
        dimension: int,
        base_url: str,
        timeout_seconds: float,
        max_retries: int,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self.version = version
        self.dimension = dimension
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.transport = transport

    @property
    def identity(self) -> EmbeddingIdentity:
        return EmbeddingIdentity(self.name, self.model, self.version, self.dimension)

    async def embed(self, texts: list[str], *, input_type: str = "document") -> EmbeddingBatch:
        payload: dict[str, Any] = {"model": self.model, "input": texts}
        last_error: Exception | None = None
        async with httpx.AsyncClient(
            timeout=self.timeout_seconds, transport=self.transport
        ) as client:
            for attempt in range(self.max_retries + 1):
                try:
                    response = await client.post(f"{self.base_url}/api/embed", json=payload)
                    if response.status_code >= 500 or response.status_code == 429:
                        raise EmbeddingUnavailableError(
                            "The embedding provider is temporarily unavailable.",
                            {"status": response.status_code},
                        )
                    if response.status_code >= 400:
                        raise EmbeddingError(
                            "The embedding provider rejected the request.",
                            {"status": response.status_code, "body": response.text[:300]},
                        )
                    data = response.json()
                    rows = data.get("embeddings") or []
                    vectors: list[tuple[float, ...]] = []
                    for row in rows:
                        if len(row) != self.dimension:
                            raise EmbeddingDimensionError(
                                "The provider returned a vector of the wrong size.",
                                {"expected": self.dimension, "received": len(row)},
                            )
                        vectors.append(_normalize([float(value) for value in row]))
                    if len(vectors) != len(texts):
                        raise EmbeddingError(
                            "The provider returned the wrong number of vectors.",
                            {"expected": len(texts), "received": len(vectors)},
                        )
                    return EmbeddingBatch(
                        vectors=tuple(vectors),
                        model=self.model,
                        prompt_tokens=int(data.get("prompt_eval_count") or 0),
                    )
                except EmbeddingError as exc:
                    last_error = exc
                    if exc.code != "EMBEDDING_UNAVAILABLE":
                        raise
                except (httpx.HTTPError, ValueError, TypeError) as exc:
                    last_error = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(min(2.0, 0.25 * (2**attempt)))
        raise EmbeddingUnavailableError(
            "The embedding provider could not be reached.",
            {"reason": type(last_error).__name__ if last_error else "unknown"},
        )


def embedding_identity(settings: Settings | None = None) -> EmbeddingIdentity:
    config = settings or get_settings()
    return EmbeddingIdentity(
        provider=config.memory_embedding_provider,
        model=config.memory_embedding_model,
        version=config.memory_embedding_version,
        dimension=config.memory_embedding_dimension,
    )


def build_embedding_provider(settings: Settings | None = None) -> EmbeddingProvider:
    """Build the configured provider, failing loudly on misconfiguration.

    Like the LLM factory, an explicitly selected real provider with no key is an
    error rather than a silent fallback to the mock. A deployment that believes
    it is producing real embeddings must not discover otherwise from a report.
    """
    config = settings or get_settings()
    if config.memory_embedding_provider == "openai":
        key = config.memory_embedding_api_key or config.llm_api_key
        if not key:
            raise EmbeddingUnavailableError(
                "The openai embedding provider is selected but no API key is set.",
                {"provider": "openai"},
            )
        return OpenAIEmbeddingProvider(
            api_key=key,
            model=config.memory_embedding_model,
            version=config.memory_embedding_version,
            dimension=config.memory_embedding_dimension,
            base_url=config.memory_embedding_base_url,
            timeout_seconds=config.memory_embedding_timeout_seconds,
            max_retries=config.memory_embedding_max_retries,
            cost_per_1k_tokens=config.memory_embedding_cost_per_1k_tokens,
        )
    if config.memory_embedding_provider == "cohere":
        key = config.memory_embedding_api_key or config.llm_api_key
        if not key:
            raise EmbeddingUnavailableError(
                "The cohere embedding provider is selected but no API key is set.",
                {"provider": "cohere"},
            )
        return CohereEmbeddingProvider(
            api_key=key,
            model=config.memory_embedding_model,
            version=config.memory_embedding_version,
            dimension=config.memory_embedding_dimension,
            base_url=config.memory_embedding_cohere_base_url,
            timeout_seconds=config.memory_embedding_timeout_seconds,
            max_retries=config.memory_embedding_max_retries,
            cost_per_1k_tokens=config.memory_embedding_cost_per_1k_tokens,
        )
    if config.memory_embedding_provider == "ollama":
        return OllamaEmbeddingProvider(
            model=config.memory_embedding_model,
            version=config.memory_embedding_version,
            dimension=config.memory_embedding_dimension,
            base_url=config.memory_embedding_ollama_base_url,
            timeout_seconds=config.memory_embedding_timeout_seconds,
            max_retries=config.memory_embedding_max_retries,
        )
    return MockEmbeddingProvider(
        model=config.memory_embedding_model,
        version=config.memory_embedding_version,
        dimension=config.memory_embedding_dimension,
    )


@dataclass(slots=True)
class EmbeddingBatchResult:
    """Vectors plus accounting for one logical batch of chunk texts."""

    vectors: list[list[float]] = field(default_factory=list)
    prompt_tokens: int = 0
    estimated_cost: float | None = None


async def embed_texts(
    provider: EmbeddingProvider,
    texts: list[str],
    *,
    batch_size: int = 32,
    input_type: str = "document",
) -> EmbeddingBatchResult:
    """Embed *texts* in bounded batches, preserving input order.

    Batching is part of the contract rather than an optimisation left to the
    caller: a 900-chunk document sent in one request is rejected by real
    providers, and a partial batch failure must not silently shift the mapping
    between vectors and chunks.
    """
    result = EmbeddingBatchResult()
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        response = await provider.embed(batch, input_type=input_type)
        if len(response.vectors) != len(batch):
            raise EmbeddingError(
                "The embedding provider returned a mismatched batch.",
                {"expected": len(batch), "received": len(response.vectors)},
            )
        result.vectors.extend([list(vector) for vector in response.vectors])
        result.prompt_tokens += response.prompt_tokens
        if response.estimated_cost is not None:
            result.estimated_cost = (result.estimated_cost or 0.0) + response.estimated_cost
    return result
