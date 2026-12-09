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
- a database-backed ingestion queue with retries, plus OCR and ZIP expansion;
- measured retrieval/answer evaluation on an authored, versioned fixture set;
- memory/document management and citation transparency in the web workspace;
- agent-context integration and audit/observability hooks.

The implementation reuses the existing database, storage abstraction, model
provider, audit log and agent runtime. There is no external vector database.
Ingestion is a database-backed job queue in the deployed stack and remains
inline for tests and simple single-process runs.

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
- `app/modules/memory/ingestion.py` — parse → chunk → embed → index, idempotent,
  with queue enqueue/run and retry bookkeeping.
- `app/modules/memory/worker.py` — claim, process, lease recovery and loop.
- `app/modules/memory/evaluation.py` — measured retrieval/answer harness.
- `app/services/ocr.py` — optional Tesseract recognition with honest failure.
- `app/modules/memory/retrieval.py` — scoped candidate loading, BM25 + cosine
  fusion, token budget, traces, citation resolution, index status.
- `app/modules/memory/citations.py` — citation payloads and answer verification.
- `app/modules/memory/rag.py` — grounded answer orchestration and abstention.
- `app/modules/memory/service.py` — memory lifecycle and agent guidance.
- `app/modules/memory/router.py` — HTTP surface.

New persistence: `DocumentVersion`, `DocumentIngestionJob`, `DocumentSection`,
`DocumentChunk`, `ChunkEmbedding`, `AcademicMemory`, `RetrievalQuery`, created by
migration `0022_academic_memory`; queue columns and archive provenance by
`0023_ingestion_queue`. The evaluation fixtures live in
`apps/api/evaluation/memory_eval_cases.json`.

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

`POST /documents/{id}/ingest` is explicitly triggered. In the deployed stack
the setting is `memory_ingestion_mode=queue`: the request validates ownership,
records a `PENDING` job (with `requested_by_id`) and answers `202`; the worker
started by the application lifespan claims and runs it. `inline` mode runs the
same job code inside the request and is used by tests, so both paths share one
implementation. An identical request is idempotent while bytes, parser, chunker
and embedding identity are unchanged; `force=true` starts a new attempt.

The job table is the queue. Claims use `FOR UPDATE SKIP LOCKED` on PostgreSQL and
commit before slow work. A lease makes a crashed worker recoverable: an expired
lease is claimable, and a boot sweep requeues `PROCESSING` rows with no lease.
Retries use exponential backoff stored in `next_attempt_at`, capped at
`memory_job_max_attempts`; exhaustion writes `FAILED` with `RETRY_EXHAUSTED`.
Each attempt increments `attempts` and records `last_error`.

States are honest: `READY`, `PARTIAL` (chunks exist but some embeddings failed),
`UNSUPPORTED`, `FAILED`, and `PENDING`/`PROCESSING` while queued or retrying. A
successful run can carry a non-fatal warning (OCR was used, an archive member
was skipped) without pretending the result is complete or failed.

## 9. Supported formats, OCR and archives

Tested/supported extraction: PDF (`pypdf`), DOCX, PPTX, XLSX, CSV, Markdown, TXT
and common source-code files. The upload boundary accepts those same source
extensions with a controlled MIME allow-list, so the claim is reachable through
the product, not only through an internal reader.

Images (PNG/JPG/JPEG) and PDF pages with no text layer are read with Tesseract
through `pytesseract`; scanned pages are rendered with `pypdfium2`. The engine is
an OS package installed in the API image and in CI. When the binary or Python
binding is absent, `ocr_image` returns no text and a specific reason; the
pipeline reports `UNSUPPORTED` rather than claiming text it did not read.
Recognition is bounded by a pixel ceiling, a page ceiling and a per-page
timeout.

ZIP archives are expanded in memory with member-count and expanded-size caps
before decompression (zip-bomb guard). Nested archives are not expanded; they
are skipped with a stored warning, as are unsupported members. A member's path
is stored as `source_path` and appears in the citation locator, so an answer
from `bundle.zip` names the member it came from.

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
vector. Four providers are implemented:

- a deterministic hashed mock provider for offline tests and CI;
- an OpenAI-compatible provider with batching, bounded retries, dimension
  verification, timeout and optional cost tracking;
- Cohere's v2 `/embed`, which is asymmetric and therefore receives
  `search_document` during ingestion and `search_query` at retrieval;
- a local Ollama `/api/embed` client with no API key.

Tests drive the HTTP providers through `httpx.MockTransport`, asserting the
real payloads, retry on 429/5xx, and dimension rejection without a network call.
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
with a semantic weight. When embeddings are unavailable, lexical retrieval is
used with an explicit warning. There is no reranker because no measurement in
this repository justifies one.

The weight was swept on the authored fixture set while holding the corpus and
queries fixed. Weights 0.0, 0.25, 0.5, 0.65 and 0.75 all produced recall@5 =
MRR = nDCG@5 = 1.0; semantic-only (1.0) produced MRR 0.9167 and nDCG@5 0.9385.
The default remains 0.65 because the set cannot distinguish within the tied
range; it is a measured choice within a tie, not a claimed optimum.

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
have bounded retries. Ingestion is queued in the deployed stack: the job row
carries a lease and a due time, transient storage failures back off
exponentially, and exhausting the attempt budget writes a terminal
`RETRY_EXHAUSTED` failure instead of a fake progress state. Inline mode keeps
the same job code but completes it inside the request. An operator can retry a
terminal job with `force=true`, and the attempt count records every try.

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
shows per-document ingestion status; in queue mode it polls the recorded job,
says that indexing continues in the background, and surfaces OCR/archive
warnings or the terminal failure reason.

All new strings are in the English and Persian catalogues; the catalogue tests
enforce complete coverage and matching placeholders.

## 24. Observability and evaluation

The API logs structured request events and retrieval/ingestion failures with
error types, writes audit rows for memory and retrieval, and stores bounded
retrieval traces for inspection. The automatic tests exercise the full pipeline:

- memory policy, consent refusal, conflict → pending → approval, edit/delete;
- ingestion states, idempotency, section/chunk provenance;
- image OCR honesty with the engine absent, and real OCR where Tesseract exists;
- scanned-PDF OCR with a real page locator;
- ZIP expansion with member provenance, warnings and zip-bomb refusal;
- queue claim, retry with backoff, expired-lease recovery and retry exhaustion;
- hybrid retrieval, locators and trace history;
- grounded answers, citation resolution, abstention;
- fabricated citation removal, injection wrapping;
- workspace isolation at SQL boundary;
- deletion propagation to chunks, embeddings and traces;
- index status identity/counts;
- every claimed ingestion format end to end;
- current-version-only retrieval and counts;
- agent guidance containing only approved, non-sensitive memory;
- Cohere/Ollama payloads, asymmetry, retries and dimension checks.

### Measured evaluation

`app/modules/memory/evaluation.py` scores an authored fixture set
(`apps/api/evaluation/memory_eval_cases.json`: three documents, six answerable
questions, one empty-evidence abstention probe) through the real retrieval and
answer paths at `k=5`, with the mock provider and mock embeddings.

| Metric | Measured |
| --- | --- |
| recall@5 | 1.0 |
| MRR | 1.0 |
| nDCG@5 | 1.0 |
| answer accuracy | 1.0 |
| grounded rate | 1.0 |
| citation precision | 1.0 |
| abstention accuracy | 1.0 |

These values are real for that fixture set and do not generalise: the corpus is
tiny, the questions share their author with the retrieval code, and the mock
provider answers extractively from the top chunk. They are a regression floor
and a way to compare hybrid weights on identical inputs, not a benchmark of a
hosted model or unseen student material. The weight sweep is reported in
section 15.

## 25. Verification, files, gaps and final status

Local verification:

| Gate | Result |
| --- | --- |
| `pytest -q` (API) | 667 passed, 1 skipped (live Docker sandbox opt-in) |
| `tests/test_migrations.py` | migration/schema parity green |
| `ruff check app tests alembic` | clean |
| `mypy app` | clean (206 files) |
| Retrieval/answer evaluation | 6 answerable cases + 1 abstention probe at k=5; see section 24 |
| `vitest run` (web) | 237 passed |
| `tsc --noEmit` | clean |
| `eslint .` | clean |
| `next build` | succeeded |
| GitHub Actions `48339686060` | success — API, API (PostgreSQL), Web, End-to-end, Container image (feature commit `e0bd78c`) |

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

### Phase 12 follow-up

A second pass closed the five gaps the first report listed as non-blocking:

1. **OCR.** `app/services/ocr.py` uses Tesseract through `pytesseract` and
   renders scanned PDF pages with `pypdfium2`. Availability is checked at
   runtime; a missing engine produces no text and a specific reason, never a
   fabricated result. The API image and CI install `tesseract-ocr`.
2. **Archives.** `.zip` uploads are expanded in memory with member-count and
   expanded-size caps. Nested archives and unsupported members are skipped with
   a stored warning; each member path is kept as `source_path` and shown in the
   citation locator.
3. **Background queue.** `0023_ingestion_queue` adds `warning`,
   `requested_by_id`, `next_attempt_at`, `lease_expires_at` and a queue index.
   `worker.py` claims due or lease-expired jobs, processes them, applies
   exponential backoff and records `RETRY_EXHAUSTED` at the attempt limit. The
   lifespan starts the loop only in queue mode; tests run inline.
4. **Embedding providers.** Cohere v2 and Ollama are implemented alongside mock
   and OpenAI-compatible providers, with `input_type` asymmetry and tests over
   `httpx.MockTransport`.
5. **Measurement.** The authored fixture set and harness in
   `app/modules/memory/evaluation.py` produce the numbers in section 24 and the
   weight sweep in section 15. The limitations of that measurement are stated
   with it.

Files added/changed (excluding the user's existing web WIP and ignored local
artefacts):

- **Added:** `apps/api/app/ai/embeddings.py`,
  `apps/api/app/modules/memory/{policy,chunking,ingestion,worker,evaluation,retrieval,citations,rag,service,schemas,router}.py`,
  `apps/api/app/services/ocr.py`,
  `apps/api/alembic/versions/0022_academic_memory.py`,
  `apps/api/alembic/versions/0023_ingestion_queue.py`,
  `apps/api/evaluation/memory_eval_cases.json`,
  `apps/api/tests/{test_memory_rag,test_memory_evaluation,test_ocr,test_embeddings}.py`,
  `apps/web/lib/memory-types.ts`,
  `apps/web/components/agent-workspace/memory-panel.tsx`,
  `apps/web/tests/unit/memory-panel.test.tsx`,
  `docs/architecture/memory-rag.md`, this report.
- **Changed:** config, enums, entities/models export, `main.py`, mock provider,
  extraction, documents router, agent service/context integration, test
  conftest, agent runtime test call, web API client, context panel, resources
  section, i18n catalogue, architecture overview, Dockerfile, Compose, CI
  install steps, and a type-only numpy annotation fix in the pre-existing
  intelligence training module.

Remaining limits, stated rather than hidden:

- OCR defaults to English; other scripts need the matching Tesseract language
  package in the image.
- Nested archives are skipped, not recursively expanded.
- Queue throughput is one loop per API process; there is no separate worker
  deployment or dead-letter UI beyond the job row and its terminal state.
- The evaluation fixture set is authored, small, and scored with the mock
  provider; its 1.0 values are a regression floor, not an accuracy benchmark.
- Superseded document versions remain as provenance but are excluded from
  retrieval and counts.

Commits: `8006d91` (Phase 12 feature), `dd3d590` (CI record), `53c891d`
(audit fixes), `e0bd78c` (follow-up: OCR, archives, queue, providers,
evaluation), plus this CI-record commit.

READY WITH DOCUMENTED LIMITS
