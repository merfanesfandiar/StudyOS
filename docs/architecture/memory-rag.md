# Academic memory and retrieval-augmented generation

Phase 12 adds two related pieces of infrastructure:

- **Academic memory** — small, typed, provenance-carrying records about a
  student, course or assignment, with review, consent, retention and deletion.
- **Document retrieval** — structure-preserving ingestion of uploaded sources,
  provider-independent embeddings, hybrid search scoped to one assignment, and
  grounded answers whose citations resolve to stored chunks.

Both reuse the existing PostgreSQL/SQLite database, storage abstraction, model
provider, audit log and agent context assembly. There is no external vector
database and no background worker.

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

`POST /documents/{id}/ingest` runs synchronously and is explicitly triggered.
A repeated request is idempotent while the source bytes, parser, chunker and
embedding identity are unchanged; `force=true` starts another attempt.

States are the real outcomes, not optimistic placeholders:

- `READY` — sections, chunks and current embeddings all exist.
- `PARTIAL` — chunks were written but some embeddings failed; lexical retrieval
  still works.
- `UNSUPPORTED` — the format cannot be parsed here (images without OCR,
  archives without expansion).
- `FAILED` — parse or storage failure, with `failure_code` and `last_error`.
- `PENDING` / `PROCESSING` — reserved for a future worker; the synchronous path
  moves through them inside one request.

Supported extraction:

| Format | Reader | Provenance |
| --- | --- | --- |
| PDF | `pypdf` | page ranges |
| DOCX | ZIP + XML | paragraphs, heading styles |
| PPTX | ZIP + XML | slide numbers |
| XLSX | ZIP + XML | sheet names |
| CSV | standard library | row blocks |
| Markdown | standard library | headings, sections |
| TXT | standard library | text sections |
| Source code (`.py`, `.js`, `.ts`, `.java`, `.sql`, …) | standard library | text sections |
| PNG/JPG/JPEG | none | **UNSUPPORTED** — no OCR engine is installed |
| ZIP and other files | none | **UNSUPPORTED** — not expanded |

Archive reads are bounded before decompression (part count and 64 MB expanded
size) as a zip-bomb guard. Upload-time validation remains the outer boundary.

Each attempt stores `DocumentVersion` (content hash), `DocumentIngestionJob`
(attempts, status, failure, embedding identity), `DocumentSection` (heading,
level, page range, character range) and `DocumentChunk` (ordinal, section,
page, character span, token estimate, chunker version). Re-chunking or
re-embedding is a new attempt with a new version; old embeddings are not mixed
with a different identity.

## Embeddings

`app/ai/embeddings.py` defines `EmbeddingIdentity(provider, model, version,
dimension)` and a provider contract with two implementations:

- `mock` — deterministic hashed vectors, offline and free, used by tests and CI.
- `openai` — an OpenAI-compatible `/embeddings` call with batching, bounded
  retries, dimension verification and optional cost tracking.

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

The default weight is a documented starting point, not a tuned result. No
reranker is enabled because no measurement in this repository justifies one.
If embeddings are unavailable, retrieval degrades to lexical with a warning
instead of failing the request.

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
action per document and shows the real ingestion status and chunk counts.

## Evaluation and known limits

Tests exercise the real pipeline through the API: upload → ingest → chunk →
embed → retrieve → answer → verify citation → delete. Every claimed ingestion
format is exercised end to end (PDF, DOCX, PPTX, XLSX, CSV, Markdown, TXT and
source code), and the suite includes a deterministic two-document ranking
fixture, current-version-only retrieval, agent-guidance filtering, citation
resolution, abstention, injection wrapping and deletion propagation. No
retrieval-accuracy, citation-accuracy or answer-quality number is claimed,
because no labelled evaluation set exists in this repository yet; the ranking
fixture is a behavioural check, not an accuracy measurement.

Known limits, stated rather than hidden:

- Images are not OCR'd; archives are not expanded.
- Ingestion is synchronous; there is no queue or retry worker.
- Hybrid weights are defaults pending measurement.
- Only the deterministic mock embedder and the OpenAI-compatible adapter are
  implemented and tested; other providers need an adapter.
- Postgres is the deployment dialect; migration parity is exercised by the
  automated Alembic tests on SQLite.
