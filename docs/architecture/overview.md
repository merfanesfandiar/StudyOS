# Architecture

## Shape

StudyOS is a modular monolith: one FastAPI service and one Next.js application, plus
PostgreSQL and a filesystem volume. The backend is organized by domain module, not by technical
layer, so a feature can be read end to end in one directory.

```text
apps/api/app
  core/         settings, security, errors, logging, dependencies
  db/           engine, session, declarative base
  models/       SQLAlchemy entities and enums
  schemas/      Pydantic request and response contracts
  modules/      auth, courses, assignments, documents, dashboard, notifications,
                analysis, planning, agent, health
  storage/      StorageService abstraction and local implementation
  services/     cross-module helpers (audit, file validation, events)
  scripts/      operational scripts such as the demo seed
```

Deviations from the originally suggested layout, and why, are recorded in
[decisions/0004-repository-layout.md](decisions/0004-repository-layout.md).

## Domain model

```mermaid
erDiagram
    User ||--o{ WorkspaceMember : "joins"
    User ||--o{ Workspace : owns
    Workspace ||--o{ WorkspaceMember : has
    Workspace ||--o{ Course : contains
    Workspace ||--o{ Assignment : contains
    User ||--o{ Notification : receives
    User ||--o{ AuditLog : acts
    Course ||--o{ Assignment : "has (RESTRICT on delete)"
    Assignment ||--o{ AssignmentRequirement : "has (CASCADE)"
    Assignment ||--o{ AssignmentConstraint : "has (CASCADE)"
    Assignment ||--o{ EvaluationCriterion : "has (CASCADE)"
    Assignment ||--o{ Document : "has (CASCADE)"

    User {
        uuid id PK
        string name
        string email UK
        string password_hash
        timestamptz created_at
        timestamptz updated_at
    }
    Workspace {
        uuid id PK
        string name
        uuid owner_id FK
    }
    WorkspaceMember {
        uuid workspace_id PK,FK
        uuid user_id PK,FK
        string role
    }
    Course {
        uuid id PK
        uuid workspace_id FK
        string name
        string code
        text description
    }
    Assignment {
        uuid id PK
        uuid workspace_id FK
        uuid course_id FK
        string title
        text description
        timestamptz deadline
        string status
    }
    AssignmentRequirement {
        uuid id PK
        uuid assignment_id FK
        string title
        string priority
        string type
    }
    AssignmentConstraint {
        uuid id PK
        uuid assignment_id FK
        string title
        text description
        string value
    }
    EvaluationCriterion {
        uuid id PK
        uuid assignment_id FK
        string title
        numeric weight
    }
    Document {
        uuid id PK
        uuid assignment_id FK
        string filename
        string storage_key UK
        string mime_type
        integer size
    }
    Notification {
        uuid id PK
        uuid user_id FK
        string type
        string title
        text message
        timestamptz read_at
        timestamptz created_at
    }
    AuditLog {
        uuid id PK
        uuid user_id FK
        uuid workspace_id FK
        string event_type
        string entity_type
        uuid entity_id
        json metadata_json
        timestamptz created_at
    }
```

Every course, assignment, and document belongs to a workspace. Nested records (requirements,
constraints, criteria, documents) inherit tenancy from their assignment.

Deletion behaviour is deliberate and asymmetric: nested specification records cascade with their
assignment, but a course with assignments is rejected (`RESTRICT`) rather than silently taking the
student's work with it. Audit rows are detached, not deleted, when their user or workspace is
removed.

## Tenancy enforcement

A session cookie carries a signed JWT with the user ID. The dependency layer resolves the caller's
workspace from their memberships, and every handler filters queries by `workspace_id`. Resources are
loaded through ownership helpers, so an ID from another workspace returns 404 rather than leaking
existence. Multi-workspace selection is deliberately out of scope, but the dependency is the single
seam where it would be introduced.

Registration creates the user, a workspace, and an owner membership in one transaction, so a new
account is immediately usable.

## Data integrity rules

- Course codes are unique per workspace (`uq_courses_workspace_code`).
- Criterion weights are stored as `NUMERIC(5,2)` and summed server side with `Decimal`. Weights and
  `criteria_total` are serialized as **strings** (`"25.50"`, `"100.00"`) so no binary float rounding can
  make a balanced 100 look wrong. More than two decimal places is a 422
  (`INVALID_WEIGHT_PRECISION`) rather than a silent rounding.
- Requirement codes come from a per-assignment high-water sequence allocated in the same transaction as
  the insert, so two concurrent creates cannot be handed the same number (409
  `REQUIREMENT_SEQUENCE_CONFLICT`). Numbers are never reused after a delete, which keeps an old
  `REQ-002` unambiguously referring to the same work in the audit trail.
- Readiness is derived, never trusted. A blocking check failing demotes a ready assignment to
  `INCOMPLETE`; promoting back to `READY_FOR_ANALYSIS` always requires an explicit request, so a silent
  background edit can never hand a student a green light they did not confirm.
- Dependencies may not form cycles, and self-dependency is rejected; the graph read reports `has_cycles`
  rather than failing outright so a bad link can still be inspected and repaired.
- Deleting a course that still has assignments is rejected rather than cascading.
- Timestamps are stored as timezone-aware UTC. The frontend converts to and from `datetime-local`
  strings so students always see their own local time.

## Documents

Uploads go through `StorageService`, which today resolves to `LocalStorage`. The service interface
takes an assignment ID and a safe filename and returns a generated key; the API stores only the key,
never a user-supplied path. Downloads are streamed through an authenticated endpoint, and
`Content-Disposition` is always attachment-style so assignment documents cannot execute in the app
origin. Swapping in S3 or another backend means implementing the same interface.

## Frontend

The web app uses the Next.js App Router. The server shells render layout and static content; data
fetching happens in client components through a single typed API client that always sends
credentials. Authentication state is held in one provider that revalidates the session on load and on
route changes.

Two details worth knowing:

- `NEXT_PUBLIC_API_URL` is inlined at build time, so the Docker build receives it as a build argument.
- Submit buttons stay disabled until hydration completes. Without that, a click on a not-yet-hydrated
  button triggers a native form GET, which would put typed values, including passwords, into the URL.

## Observability and errors

Every request receives a request ID, which is returned in the `X-Request-ID` header and included in
structured JSON logs alongside method, path, status, and duration. Domain errors are raised as
`AppError` and rendered as a consistent envelope:

```json
{
  "error": {
    "code": "CRITERIA_TOTAL_INVALID",
    "message": "Evaluation criteria must total exactly 100% before marking an assignment ready.",
    "details": { "total": "80.00" }
  }
}
```

Validation failures use `VALIDATION_ERROR`, uniqueness violations surface as 409 `CONFLICT`, and
unexpected database problems return 503 `DATABASE_UNAVAILABLE` instead of leaking internals.

`/health` is a liveness check, `/ready` verifies database connectivity.

## Deployment topology

```text
browser ──> web (Next.js, port 3000) ──> api (FastAPI, port 8000) ──> postgres (5432)
                                              │
                                              └──> upload volume
```

Compose orders startup with health checks: a one-shot `migrate` job runs `alembic upgrade head`
once and must complete successfully before the API starts; the API waits for PostgreSQL, the web
app waits for the API, and the database port binds to loopback only. Data lives in a named volume
and an upload volume, so `docker compose down` preserves state and `docker compose down -v` resets
it. The API never migrates on boot and Postgres is not published to the LAN, which keeps a stray
container or developer's laptop from drifting the schema or exposing the cluster.

## Implemented AI layer

Phases 3–5 are complete. The AI layer is fully operational and production-ready:

- **Analysis.** `READY_FOR_ANALYSIS` assignments are classified and analyzed; results are
  reviewable (accept/reject, human corrections, clarification questions), versioned via a
  monotonic `revision`, and re-analysis is idempotent.
- **Planning.** An accepted, fresh analysis (staleness is a hard signal) produces a reviewed plan
  as a stable `AcademicWorkPlan`; the plan stops for human approval before any execution.
- **Execution.** The agent runtime executes approved tasks with checkpoint gates, retries, an
  explicit tool budget, and every artifact written through `StorageService`. Tools are gated and
  audited; per the `untrusted-model` decision the runtime trusts no model output.
- No LangGraph, no microservices. The deterministic `MockLLMProvider` drives the whole loop in CI
  without credentials; the golden evaluation gate replays hand-written transcripts independently.

The seams that once were "for Phase 4" are now exercised by real consumers:

- `GET /api/v1/assignments/{id}/analysis/{analysisId}/planning-contract` returns a
  `PlanningContract` that the planner consumes without parsing raw model text.
- `is_stale` is a hard signal: a stale analysis cannot be planned against silently.
- `PlanningContractRequirement` and `PlanningContractDeliverable` carry provenance
  (`source_kind`, `source_reference`) so the planner knows what came from the brief vs.
  AI inference.
- `SpecializedAnalysis` carries domain-specific data (e.g. `analyzer: "mathematics"`)
  keyed by `AssignmentType`, keeping the universal core programming-agnostic.

## Verification

Produced work is independently evaluated by the Phase 10 Academic Verification
Engine — deterministic checks first, explicit `UNVERIFIED` for everything it
cannot check, and rubric scores that are always labelled as estimates.
See [verification.md](verification.md) for the validator registry, evidence
model, API, and how to add a validator.

A completed run's gaps can drive a new plan version: actionable criteria,
requirements and high-severity findings become traceable `REVISE` tasks, while
`UNVERIFIED` items are never treated as failures. The prior version is never
mutated and the new one still needs approval.
See [learning-loop.md](learning-loop.md) for the promotion, gap-projection and
re-planning rules.

## ML intelligence

The ML intelligence layer adds a narrow prediction layer over recorded task history: duration and
failure estimates for plan tasks, served by deterministic baselines until a
workspace-scoped model beats them on held-out data and passes a promotion gate.
Every prediction carries its feature snapshot, source, uncertainty and eventual
outcome; only `PRODUCTION` models serve, and a missing or invalid artifact falls
back to the baseline. The failure model remains awaiting data because the
available history contains no failures, and the layer says so rather than
inventing a classifier.
See [ml-intelligence.md](ml-intelligence.md) for the feature contract, training
gate, tenancy rules, and known limits.

## Academic memory and retrieval

Phase 12 adds typed academic memory and document retrieval without a vector
database or a background worker. Memory rows carry category, scope, source
type, sensitivity, consent, review status and retention; model-written entries
start pending and only approved, non-sensitive entries reach model context.
Uploaded documents are parsed with structure preserved, chunked with character
and page locators, embedded under a tracked `(provider, model, version,
dimension)` identity, and searched with SQL-scoped hybrid scoring. Answers cite
resolved stored chunks or abstain; retrieved text is treated as untrusted data
and cannot change permissions or tools.
See [memory-rag.md](memory-rag.md) for the policy table, supported formats,
provider contract, deletion propagation and known limits.

## Decisions

Architecture decision records live next to this file:

- [0001 Cookie-based session authentication](decisions/0001-cookie-session-auth.md)
- [0002 Storage service abstraction](decisions/0002-storage-abstraction.md)
- [0003 Workspace tenancy and ownership checks](decisions/0003-workspace-tenancy.md)
- [0004 Repository layout](decisions/0004-repository-layout.md)
- [0005 Local development database](decisions/0005-local-development-database.md)
