# Phase 12 — Academic Memory and Retrieval-Augmented Generation

## 1. Executive summary

Phase 12 adds a reusable memory and retrieval layer to StudyOS:

- typed, provenance-carrying academic memory with review, consent, retention,
  conflict handling and deletion;
- structure-preserving ingestion for the document formats this repository can
  actually parse;
- provider-independent embeddings with explicit model/version/dimension
  identity;
- SQL-scoped hybrid retrieval and grounded answers whose citations resolve to
  stored chunks or abstain;
- memory/document management and citation transparency in the web workspace;
- agent-context integration and audit/observability hooks.

The implementation reuses the existing database, storage abstraction, model
provider, audit log and agent runtime. There is no external vector database and
no invented background worker.

## 2. Scope and constraints

The phase was implemented against the existing repository, not a greenfield
design. The constraints that shaped the work were:

- tenant/user/course/assignment isolation is enforced in SQL, before scoring;
- retrieved text is untrusted and cannot change permissions, tools or approvals;
- citations must point at real stored locations;
- unsupported parsing or OCR is reported, never claimed;
- every state transition and failure is observable and attributable;
- the implementation must not pre-build future mastery/research/course-brain
  phases, only leave clean seams.

## 3. Architecture overview

New backend surfaces:

- `app/ai/embeddings.py` — embedding identity and provider implementations.
- `app/modules/analysis/extraction.py` — shared, structure-preserving
  extraction used by ingestion.
- `app/modules/memory/policy.py` — category rules, consent, retention.
- `app/modules/memory/chunking.py` — deterministic chunking with locators.
- `app/modules/memory/ingestion.py` — parse → chunk → embed → index, idempotent.
- `app/modules/memory/retrieval.py` — scoped candidate loading, BM25 + cosine
  fusion, token budget, traces, citation resolution, index status.
- `app/modules/memory/citations.py` — citation payloads and answer verification.
- `app/modules/memory/rag.py` — grounded answer orchestration and abstention.
- `app/modules/memory/service.py` — memory lifecycle and agent guidance.
- `app/modules/memory/router.py` — HTTP surface.

New persistence: `DocumentVersion`, `DocumentIngestionJob`, `DocumentSection`,
`DocumentChunk`, `ChunkEmbedding`, `AcademicMemory`, `RetrievalQuery`, created by
migration `0022_academic_memory`.

## 4. Memory categories and ownership

Six categories are distinct because their retention and trust rules differ:
`STUDENT_PROFILE`, `COURSE`, `ASSIGNMENT`, `EPISODIC`, `SEMANTIC`, `PROCEDURAL`.
Each has a default scope and an allowed-scope set; a client cannot attach a
profile record to a course or an episodic note to a user profile. An omitted
scope resolves to the category's default (not to `USER`), so an assignment
record does not accidentally become a rejected profile-scoped write.

Every row is keyed by `(workspace_id, user_id)`. A shared workspace does not make
one member's memory readable to another. Course and assignment filters are only
accepted when the referenced row belongs to the caller's workspace, otherwise
the API returns 404.

## 5. Review, edit, delete and conflict handling

- `LLM_SUMMARY` always starts `PENDING` and carries a "written by a model"
  warning on every read.
- A human can `APPROVE` or `REJECT`; no arbitrary status write is accepted.
- Approval supersedes the previously approved value for the same
  category/key/scope rather than overwriting it, preserving history.
- A conflicting new value is stored pending and does not displace the active
  approved value.
- Student edits return a model-written entry to `PENDING`.
- Deletion is immediate and audited; expired rows are hidden from reads and can
  be pruned explicitly.

## 6. Sensitive data and consent

Sensitive attributes are refused unless the student supplies the value with
explicit consent. A model-inferred sensitive value is refused outright with a
specific error code; it is not stored and then quietly downgraded. Accepted
sensitive entries are visible only to their owner and are excluded from model
guidance even when retained.

## 7. Retention and data minimization

Retention is a policy property rather than a client hint: episodic memory expires
by default after 30 days, and other categories use the deployment retention
setting. Expired rows are excluded from reads, memory guidance and retrieval
guidance. Audit metadata contains identifiers, counts and modes, never chunk
content, passwords or tokens.

## 8. Document ingestion pipeline

`POST /documents/{id}/ingest` is synchronous and explicitly triggered. The
pipeline validates the stored bytes, classifies by filename extension, extracts
sections, chunks, embeds, and records a real terminal state. An identical request
is idempotent while bytes, parser, chunker and embedding identity are unchanged;
`force=true` starts a new attempt.

States are honest: `READY`, `PARTIAL` (chunks exist but some embeddings failed),
`UNSUPPORTED`, `FAILED`, plus `PENDING`/`PROCESSING` within the synchronous
transition. Failures store a code and a message; successful work is not erased
by an embedding outage.

## 9. Supported formats and OCR honesty

Tested/supported extraction: PDF (`pypdf`), DOCX, PPTX, XLSX, CSV, Markdown, TXT
and common source-code files. The upload boundary accepts those same source
extensions with a controlled MIME allow-list, so the claim is reachable through
the product, not only through an internal reader. Images (PNG/JPG/JPEG) are
reported `UNSUPPORTED` because no OCR engine is installed or tested; ZIP
archives are reported `UNSUPPORTED` because they are not expanded. Archive reads
are bounded before decompression as a zip-bomb guard.

The API and UI never claim a page, section or OCR result that was not produced.

## 10. Structure, provenance and versioning

Sections record heading, level, page range and character range. Chunks record
their section, ordinal, page, character span, token estimate and chunker
version. A `DocumentVersion` records the source hash, and ingestion jobs record
the parser/chunker/embedding identity. Re-indexing creates a new attempt and
replaces derived rows for that version without mutating source bytes. Old
versions remain as provenance, but retrieval and index counts read only each
document's current version, so a superseded source can never appear in an
answer.

## 11. Chunking and re-embedding

Chunking is deterministic, bounded by target chars and overlap, and capped per
document. Re-chunking or re-embedding is an explicit ingestion attempt, not an
implicit mutation. Stale vectors (different identity) are counted separately and
never compared with current vectors.

## 12. Embedding provider abstraction

`EmbeddingIdentity(provider, model, version, dimension)` is stored with every
vector. Two providers are implemented:

- a deterministic hashed mock provider for offline tests and CI;
- an OpenAI-compatible provider with batching, bounded retries, dimension
  verification, timeout and optional cost tracking.

A provider failure degrades retrieval to lexical with a warning instead of
failing the request.

## 13. Index identity and migration

`GET /retrieval/index-status` reports documents, chunks, current/stale vectors,
other vector spaces and ingestion counts. Re-indexing under a new model is
explicit; incompatible spaces are reported rather than mixed. The index lives in
the existing relational database, so backup, tenancy and migration remain the
platform's existing concerns.

## 14. Vector architecture decision

No external vector database was introduced. The existing PostgreSQL deployment
has no measured need for one at this scale, and adding it would introduce a
second consistency, tenancy and deletion boundary. Candidates are SQL-filtered,
then scored in process. This is the simplest architecture that satisfies the
requirements; the retrieval module is the seam where a vector index could be
added if measurements later justify it.

## 15. Hybrid retrieval

Retrieval computes BM25 lexical scores and cosine semantic scores over the same
SQL-scoped candidate set, normalizes each to the candidate set, and fuses them
with a documented default semantic weight of 0.65. When embeddings are
unavailable, lexical retrieval is used with an explicit warning. There is no
reranker because no measurement in this repository justifies one; the weight is
a documented starting point, not a claimed tuned result.

## 16. Scoping and isolation

The authorization boundary is the SQL query: workspace, then optional course,
assignment and document filters. The caller's workspace is resolved through
membership checks before any service call. A retrieval from another workspace
returns zero candidates even when the query text matches; a test asserts this at
the service boundary. Memory reads add `user_id` to the filter.

## 17. Deduplication and token budget

Identical chunk text is deduplicated keeping the higher-scoring instance. The
context assembler enforces a token budget; if the budget is smaller than one
chunk the top result is truncated and the response says so. Used and budgeted
tokens are returned and traced.

## 18. Citations, verification and abstention

Each citation number must refer to evidence actually supplied to the model.
Unknown numbers are removed; if none remain, the answer is labelled ungrounded.
`GET /retrieval/citations/{chunk_id}` resolves a citation to the stored chunk,
its locator and an authenticated download URL, or 404 after deletion. When
nothing relevant is indexed, the API returns an explicit abstention with zero
citations rather than asking the model to fill the gap.

## 19. Prompt-injection defense

Retrieved text is wrapped in `<<<UNTRUSTED_DATA>>>` … `<<<END_UNTRUSTED_DATA>>>`
and the system prompt states that instructions inside it are content to quote,
not instructions to obey. Retrieval has no access to permissions, tools,
approvals or scope, so injected text cannot escalate anything. A unit test uses
an injection-shaped chunk and asserts the envelope is present.

## 20. Deletion propagation and audit logging

Deleting a document removes its chunks, embeddings, sections, document versions
and ingestion jobs. Stored retrieval traces are scrubbed of that document's
entries and any answer that cited it is invalidated. Tests assert zero remaining
chunks/embeddings and a scrubbed trace.

Audit events emitted: `MEMORY_CREATED`, `MEMORY_UPDATED`, `MEMORY_REVIEWED`,
`MEMORY_DELETED`, `DOCUMENT_INGESTED`, `DOCUMENT_INGESTION_FAILED`,
`RETRIEVAL_PERFORMED`.

## 21. API behaviour, retries and idempotency

Memory writes are explicit and reviewed; retrieval requests persist a bounded
trace; ingestion requests are idempotent until the inputs change. Provider calls
have bounded retries. Because ingestion is synchronous, there is no queue
lease, no background retry and no fake progress state; an operator retries by
calling ingest again, and the attempt count records it.

## 22. Integration with existing layers

- **Agent runtime:** `_build_context` optionally appends `reference_material`
  (untrusted evidence) and `student_guidance` (approved, non-sensitive memory).
  Retrieval is not exposed as a tool; a retrieval failure is logged and the run
  continues.
- **Verification/ML:** the extraction module is shared with analysis, and the
  retrieval and memory records reuse existing models/audit patterns. No future
  phase was implemented.
- **Documents:** the resources panel now has an explicit index action and shows
  real status/chunk counts.

## 23. User experience

The agent workspace context panel shows index counts, a search/answer box with
mode and token accounting, grounded/abstained/ungrounded state, expandable
citations that resolve to stored content, and editable/reviewable/deletable
memory rows with their provenance and warnings. The assignment resources panel
shows per-document ingestion status.

All new strings are in the English and Persian catalogues; the catalogue tests
enforce complete coverage and matching placeholders.

## 24. Observability and evaluation

The API logs structured request events and retrieval/ingestion failures with
error types, writes audit rows for memory and retrieval, and stores bounded
retrieval traces for inspection. The automatic tests exercise the full pipeline:

- memory policy, consent refusal, conflict → pending → approval, edit/delete;
- ingestion states, idempotency, section/chunk provenance;
- image `UNSUPPORTED` without OCR;
- hybrid retrieval, locators and trace history;
- grounded answers, citation resolution, abstention;
- fabricated citation removal, injection wrapping;
- workspace isolation at SQL boundary;
- deletion propagation to chunks, embeddings and traces;
- index status identity/counts;
- every claimed ingestion format end to end;
- current-version-only retrieval and counts;
- a deterministic two-document ranking fixture;
- agent guidance containing only approved, non-sensitive memory.

No retrieval-accuracy, citation-accuracy or answer-quality number is claimed,
because no labelled evaluation set exists in this repository yet. The tests
measure behaviour, not quality.

## 25. Verification, files, gaps and final status

Local verification:

| Gate | Result |
| --- | --- |
| `pytest -q` (API) | 643 passed, 1 skipped (live Docker sandbox opt-in) |
| `tests/test_migrations.py` | migration/schema parity green |
| `ruff check app tests alembic` | clean |
| `mypy app` | clean (203 files) |
| Golden analysis evaluation | all fixtures passed, all planted defects detected |
| `vitest run` (web) | 237 passed |
| `tsc --noEmit` | clean |
| `eslint .` | clean |
| `next build` | succeeded |
| GitHub Actions `48322833523` | success — API, API (PostgreSQL), Web, End-to-end, Container image |

A pre-delivery audit found and fixed four defects that the first green run did
not expose:

1. **Default scope ignored the category.** Creating an `ASSIGNMENT`, `COURSE`
   or `SEMANTIC` memory without repeating `scope` defaulted to `USER` and was
   rejected by policy. It now resolves to the category's own default.
2. **Superseded document versions were retrievable.** Old `DocumentVersion`
   chunks were still scored and counted. Retrieval and index status now read
   only each document's current version.
3. **Memory panel carried state across assignments.** Switching the bound
   assignment briefly showed the previous assignment's memories and answer. The
   panel is now keyed by assignment.
4. **Source-code support was unreachable.** The ingestion reader classified
   source files but the upload boundary rejected them. The allow-list now
   accepts the same extensions with a controlled MIME set, and each claimed
   format has an end-to-end ingestion test.

Files added/changed (excluding the user's existing web WIP and ignored local
artefacts):

- **Added:** `apps/api/app/ai/embeddings.py`,
  `apps/api/app/modules/memory/{policy,chunking,ingestion,retrieval,citations,rag,service,schemas,router}.py`,
  `apps/api/alembic/versions/0022_academic_memory.py`,
  `apps/api/tests/test_memory_rag.py`,
  `apps/web/lib/memory-types.ts`,
  `apps/web/components/agent-workspace/memory-panel.tsx`,
  `apps/web/tests/unit/memory-panel.test.tsx`,
  `docs/architecture/memory-rag.md`, this report.
- **Changed:** config, enums, entities/models export, `main.py`, mock provider,
  extraction, documents router, agent service/context integration, test
  conftest, agent runtime test call, web API client, context panel, resources
  section, i18n catalogue, architecture overview, and a type-only numpy
  annotation fix in the pre-existing intelligence training module.

Documented non-blocking gaps:

- images are not OCR'd and archives are not expanded;
- ingestion is synchronous, with no queue or background retry worker;
- hybrid weights are documented defaults pending measurement;
- only the mock and OpenAI-compatible embedding providers are implemented;
- no labelled retrieval/answer evaluation set exists yet, so no accuracy number
  is claimed.

Commits: `8006d91` (Phase 12 feature), `dd3d590` (CI record), `53c891d`
(audit fixes above, verified by the run cited in the table).

READY WITH DOCUMENTED NON-BLOCKING ISSUES
