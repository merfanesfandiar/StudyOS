# Academic memory and retrieval-augmented generation

Phase 12 adds two related pieces of infrastructure:

- **Academic memory** — small, typed, provenance-carrying records about a
  student, course or assignment, with review, consent, retention and deletion.
- **Document retrieval** — structure-preserving ingestion of uploaded sources,
  provider-independent embeddings, hybrid search scoped to one assignment, and
  grounded answers whose citations resolve to stored chunks.

Both reuse the existing PostgreSQL/SQLite database, storage abstraction, model
provider, audit log and agent context assembly. There is no external vector
database; retrieval stays SQL-scoped. Ingestion runs as a database-backed job
queue by default in the deployed stack, with an inline mode for tests and
single-process setups.

## Memory categories and policy

Memory is not one bucket. `app/modules/memory/policy.py` owns the rules:

| Category | Default scope | Default source | Review | Retention |
| --- | --- | --- | --- | --- |
| `STUDENT_PROFILE` | `USER` | `USER_FACT` | none | deployment default |
| `COURSE` | `COURSE` | `USER_FACT` | none | deployment default |
| `ASSIGNMENT` | `ASSIGNMENT` | `SYSTEM_OBSERVATION` | none | deployment default |
| `EPISODIC` | `WORKSPACE` | `SYSTEM_OBSERVATION` | none | 30 days (`memory_episodic_retention_days`) |
| `SEMANTIC` | `WORKSPACE` | `SOURCE_EVIDENCE` | none | deployment default |
| `PROCEDURAL` | `WORKSPACE` | `USER_FACT` | none | deployment default |

A policy accepts only the scopes it lists, so a client cannot attach a profile
fact to a course. `LLM_SUMMARY` always starts `PENDING`; only a human review can
`APPROVE` or `REJECT` it. Approving a pending entry supersedes the previously
approved value with the same category/key rather than overwriting it, so the
history stays inspectable.

An edit by the student returns a model-written entry to `PENDING`. Deleting an
entry removes it; expired entries are filtered from reads and can be pruned
explicitly with `POST /memory/prune`.

### Provenance, sensitivity and consent

`source_type` records where a statement came from:

- `USER_FACT` — the student said it.
- `SYSTEM_OBSERVATION` — the system recorded a deterministic event.
- `LLM_SUMMARY` — a model wrote it; never silently authoritative.
- `SOURCE_EVIDENCE` — a document/chunk, with `source_ref` pointing at it.

Sensitive attributes are refused unless the student supplies the value with
explicit consent (`consent_granted`). A sensitive value inferred by a model is
refused outright (`MEMORY_SENSITIVE_INFERENCE_REFUSED`); it is never stored and
downgraded. Sensitive entries are excluded from model context even when stored,
because "retain this for me" and "send this to a third-party provider" are
different decisions.

Every read regenerates policy warnings (`pending review`, `written by a model`,
`sensitive`) instead of storing them as facts.

## Ingestion pipeline

`POST /documents/{id}/ingest` is explicitly triggered. In the deployed stack
(`memory_ingestion_mode=queue`) it records a `PENDING` job and answers `202`;
the worker started by the application lifespan claims it, runs extraction and
embedding, and commits the result. `inline` mode runs the same job code inside
the request and is what the test suite uses, so both paths share one
implementation of correctness. A repeated request is idempotent while the
source bytes, parser, chunker and embedding identity are unchanged;
`force=true` starts another attempt.

The job table is the queue, so no Redis or broker is required:

- a worker claims with `FOR UPDATE SKIP LOCKED` on PostgreSQL (plain claim on
  SQLite) and commits the claim before doing slow work;
- the row carries a lease; if the worker dies, an expired lease is claimable
  again, and a boot sweep requeues `PROCESSING` rows that never wrote a lease;
- retry delay lives on `next_attempt_at` with exponential backoff and a capped
  maximum; after `memory_job_max_attempts` the status is `FAILED` with
  `RETRY_EXHAUSTED` rather than retrying forever;
- every attempt increments `attempts` and records `last_error`, so an operator
  sees why a document is waiting instead of an infinite spinner.

States are the real outcomes, not optimistic placeholders:

- `READY` — sections, chunks and current embeddings all exist.
- `PARTIAL` — chunks were written but some embeddings failed; lexical retrieval
  still works.
- `UNSUPPORTED` — the format cannot be parsed here (for example, OCR is
  disabled or the engine is absent and the file has no text layer).
- `FAILED` — parse or storage failure, with `failure_code` and `last_error`;
  `RETRY_EXHAUSTED` is the terminal failure after the attempt budget.
- `PENDING` / `PROCESSING` — a queued job in the worker's hands, or waiting for
  its next attempt (`next_attempt_at`).

Supported extraction:

| Format | Reader | Provenance |
| --- | --- | --- |
| PDF | `pypdf`; `pypdfium2` + Tesseract for scanned pages | page ranges |
| DOCX | ZIP + XML | paragraphs, heading styles |
| PPTX | ZIP + XML | slide numbers |
| XLSX | ZIP + XML | sheet names |
| CSV | standard library | row blocks |
| Markdown | standard library | headings, sections |
| TXT | standard library | text sections |
| Source code (`.py`, `.js`, `.ts`, `.java`, `.sql`, …) | standard library | text sections |
| PNG/JPG/JPEG | Pillow + Tesseract (`memory_ocr_enabled`) | OCR text, no invented page |
| ZIP (`.zip`) | `zipfile` | member path in `source_path` |
| Unknown binary | none | `UNSUPPORTED` with a specific reason |

OCR degrades honestly. When `pytesseract` or the `tesseract` binary is missing,
`ocr_image` returns no text and a reason; the pipeline never reports recognised
text it did not get. Recognition is bounded by a pixel ceiling, a page ceiling
and a per-page timeout. Tesseract is installed in the API image and in CI; the
real-OCR tests skip with an explicit reason on a machine without it.

Archives are expanded in memory with member-count and expanded-size caps
before decompression (the zip-bomb guard). Nested archives are **not**
expanded: they are skipped with a stored warning. Unsupported members are
skipped with a warning too, so a partial archive is never presented as
complete. Each member's path is stored as `DocumentSection.source_path` and
appears in the citation locator.

Each attempt stores `DocumentVersion` (content hash), `DocumentIngestionJob`
(attempts, status, failure, warnings, queue timing, embedding identity),
`DocumentSection` (heading, level, page range, character range, archive member
path) and `DocumentChunk` (ordinal, section, page, character span, token
estimate, chunker version). Re-chunking or re-embedding is a new attempt with a
new version; old embeddings are not mixed with a different identity.

## Embeddings

`app/ai/embeddings.py` defines `EmbeddingIdentity(provider, model, version,
dimension)` and a provider contract. Implementations:

- `mock` — deterministic hashed vectors, offline and free, used by tests and CI.
- `openai` — an OpenAI-compatible `/embeddings` call with batching, bounded
  retries, dimension verification and optional cost tracking.
- `cohere` — Cohere's v2 `/embed` endpoint. The v2 API is asymmetric, so
  ingestion sends `input_type=search_document` and query embedding sends
  `search_query`; the response is accepted as either v1's bare list or v2's
  `embeddings.float`.
- `ollama` — a local `/api/embed` server, no API key; useful when document text
  must not leave the deployment.

Every provider is verified against the configured dimension, and the same
bounded retry policy applies to 429/5xx responses. Tests inject an
`httpx.MockTransport`, so payload shape, asymmetry and retry behaviour are
asserted without a network call or credential.

Every stored vector carries the identity that produced it. Retrieval loads only
vectors matching the configured identity and reports other spaces separately in
`GET /retrieval/index-status`, so incompatible models are never compared.
Re-indexing under a new model is an explicit ingestion, not an implicit mix.

## Retrieval

Retrieval is SQL first:

1. Filter by `workspace_id`, then optional `course_id`, `assignment_id` and
   document IDs at the database boundary. Only each document's **current**
   `DocumentVersion` is scored: superseded versions are kept for provenance but
   cannot appear in an answer or inflate the index counts.
2. Load a bounded candidate set (`memory_candidate_limit`).
3. Score with BM25 (lexical) and cosine similarity (semantic), each normalized
   to the candidate set.
4. Fuse with `memory_hybrid_semantic_weight` (default 0.65 semantic); when one
   signal is unavailable, the other is used and the response says so.
5. Deduplicate identical text, keeping the higher score.
6. Apply the token budget to the assembled context.

The default weight was checked by the evaluation harness below. On the
authored fixture set, every weight from 0.0 through 0.75 produced identical
ranking metrics (recall@5, MRR and nDCG@5 all 1.0); semantic-only (1.0)
degraded to MRR 0.9167 and nDCG@5 0.9385. The set is too small to choose a
unique optimum inside the tied range, so 0.65 remains the default as a measured
tie rather than a claimed best value. No reranker is enabled because no
measurement in this repository justifies one. If embeddings are unavailable,
retrieval degrades to lexical with a warning instead of failing the request.

`GET /retrieval/index-status` reports documents, chunks, current/stale vectors,
other vector spaces and ingestion counts for the workspace.

## Answers, citations and untrusted evidence

`POST /assignments/{id}/retrieval/answer` reuses the existing chat provider and
a versioned prompt (`academic_rag_v1`). The flow is retrieval → prompt → parse
→ verify → trace.

- Retrieved text is wrapped in `<<<UNTRUSTED_DATA>>>` … `<<<END_UNTRUSTED_DATA>>>`
  and the system prompt states that instructions inside it are content to quote,
  not instructions to obey. Retrieval never has access to permissions, tools or
  approvals, so it cannot escalate anything.
- A citation number is accepted only if it refers to evidence actually supplied
  to the model. Unknown numbers are removed; if none remain, the answer is
  labelled ungrounded.
- When no stored evidence is in scope, the service returns an abstention with
  zero citations instead of asking the model to fill the gap.
- External knowledge is opt-in and labelled; it is never presented as document
  evidence.
- `GET /retrieval/citations/{chunk_id}` resolves a citation to the stored chunk
  and returns its locator and authenticated download URL, or 404 once deleted.

Every request writes a `RetrievalQuery` trace with bounded locators (not a
second corpus copy) and an audit event. Deleting a document removes its chunks,
embeddings, sections, versions and ingestion jobs, and scrubs the document's
entries from stored traces, invalidating any answer that cited it.

## Tenancy and audit

- Workspace/course/assignment membership is checked before a memory or
  retrieval call; IDs outside the caller's workspace return 404.
- Memory reads are additionally keyed by `user_id`, so one member of a
  workspace cannot enumerate another member's personal entries.
- Audit events: `MEMORY_CREATED`, `MEMORY_UPDATED`, `MEMORY_REVIEWED`,
  `MEMORY_DELETED`, `DOCUMENT_INGESTED`, `DOCUMENT_INGESTION_FAILED`,
  `RETRIEVAL_PERFORMED`.
- Retrieval traces and audit metadata contain identifiers, counts and locators,
  never chunk content or credentials.

## Agent integration

Before an agent run assembles its context, the runtime performs an optional
retrieval over the assignment and appends two bounded blocks:

- `reference_material` — retrieved, untrusted evidence with real locators.
- `student_guidance` — approved, non-sensitive memory only.

Both are inputs to `assemble_context`, not tools. The agent cannot call
retrieval, change its filters or read another assignment through it. A retrieval
failure is logged and the run continues without the optional blocks.

## UI

The agent workspace's context panel shows:

- index counts for the assignment;
- a search/answer box with mode and token accounting;
- grounded/abstained/ungrounded state and every citation, expandable to the
  stored chunk;
- editable, reviewable and deletable memory entries with category, source and
  policy warnings.

The assignment resources section adds an explicit **Index for retrieval**
action per document. In queue mode the client polls the recorded job until a
terminal state, shows that indexing continues in the background, and surfaces
non-fatal warnings (OCR used, archive member skipped) and the terminal failure
reason instead of claiming success early.

## Evaluation and known limits

`app/modules/memory/evaluation.py` is a measured harness, not a screenshot. It
loads hand-authored cases from `apps/api/evaluation/memory_eval_cases.json`,
runs the real `search` and `answer_question` paths, and computes:

- **recall@k** — relevant chunks retrieved in the top *k*, divided by
  `min(relevant passages, k)`;
- **MRR** — reciprocal rank of the first relevant chunk;
- **nDCG@k** — binary-gain ranking quality;
- **answer accuracy** — the expected answer phrase appears in the produced
  answer;
- **grounded rate** — the answer is grounded and cites supplied evidence;
- **citation precision** — each citation points at a chunk containing the
  answer phrase;
- **abstention accuracy** — the abstention decision matches the case, and a
  correct abstention carries zero citations. The fixture probe is an
  empty-evidence query; the separate API test covers abstaining on a non-empty
  corpus with no indexed material.

Measured on the authored set (three short documents, six answerable questions,
one abstention probe, `k=5`, mock provider and mock embeddings):

| Metric | Value |
| --- | --- |
| recall@5 | 1.0 |
| MRR | 1.0 |
| nDCG@5 | 1.0 |
| answer accuracy | 1.0 |
| grounded rate | 1.0 |
| citation precision | 1.0 |
| abstention accuracy | 1.0 |

These numbers are real for this fixture set and **do not generalise**. The
corpus is tiny, the questions were written by the same authors as the
retrieval code, and the mock provider answers extractively from the top chunk.
They are useful as a regression floor and as a way to compare hybrid weights
on identical inputs; they are not a benchmark of a hosted model, of unseen
student material, or of multilingual retrieval.

The rest of the suite exercises the real pipeline through the API: upload →
ingest (inline and queued) → chunk → embed → retrieve → answer → verify
citation → delete. Every claimed ingestion format is exercised end to end
(PDF, DOCX, PPTX, XLSX, CSV, Markdown, TXT and source code), plus ZIP
expansion with member provenance, OCR engine-absent behaviour, real OCR where
Tesseract exists, queue claim/retry/lease recovery, current-version-only
retrieval, agent-guidance filtering, citation resolution, injection wrapping and
deletion propagation.

Known limits, stated rather than hidden:

- OCR language data defaults to English; other scripts need the corresponding
  `tesseract-ocr-<lang>` package in the image.
- Nested archives are skipped, not recursively expanded.
- Queue throughput is one loop per API process; there is no separate worker
  deployment or dead-letter UI, only the job row and its terminal state.
- The evaluation fixtures are authored and small; they do not measure a hosted
  model's language quality or out-of-domain behaviour.
- Postgres is the deployment dialect; migration parity is exercised by the
  automated Alembic tests on SQLite.
