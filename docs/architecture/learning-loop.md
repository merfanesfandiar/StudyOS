# Verification Learning Loop

The verification engine can say *why work should be trusted*. The learning loop
answers the next question: **what should change because of that verdict?**

It is a closed loop with three links, and each link is a projection over data
that already exists rather than a new source of truth:

```
completed agent run
  └─ artifacts promoted DRAFT → ACTIVE
       └─ verification grades the active revision
            └─ completed run projects a gap report
                 └─ re-planning adds traceable remediation tasks
                      └─ a new plan version, still requiring approval
```

Nothing in the loop invents a score, a grade or a requirement. The planner may
still propose whatever it wants; remediation is added afterwards so a gap is
covered whether or not the model addressed it.

## 1. Artifact promotion

Agent runs write artifacts as `DRAFT` while they are still producing them, and
verification reads only `ACTIVE` revisions. `activate_run_artifacts` in
`app/modules/verification/service.py` runs from `_verify_completed_run` before
the active artifact set is loaded:

* only drafts belonging to the finishing run are promoted;
* an older `ACTIVE` revision of the same `(task_id, title)` in the same
  assignment becomes `SUPERSEDED`, not deleted;
* the newest revision is what verification and the workspace read.

Without this step a completed run's own output was invisible to post-run
verification, so the rubric was scored from aggregate evidence instead of the
work just produced. That was a correctness bug, not a product choice.

## 2. Gap report

`build_gap_report` reads a **completed** verification run and returns a
`VerificationGapReport`. It adds no judgement of its own:

| Gap kind | Source | Actionable when |
| --- | --- | --- |
| Criterion | persisted `RubricEvaluation` rows, falling back to `summary_json.rubric` for older runs | status is `FAILED`/`PARTIAL`, or a score exists below `1.0` |
| Requirement | `VerificationRequirementResult` rows | status is `FAILED`/`PARTIAL` |
| Finding | `VerificationFinding` rows | severity is `CRITICAL`/`HIGH` |

`UNVERIFIED` is listed but is **never actionable**. No connected evidence means
"not checked", not "failed"; turning it into remediation work would fabricate a
judgement the verifier did not make. The report says so in `limitations`.

Requirement identity is bridged explicitly. Verification speaks in `REQ-###`;
plan tasks trace the analysis's `R1`-style keys. The only bridge is
`NormalizedRequirement.source_reference` from the latest analysis. A gap that
cannot be mapped keeps its requirement code and is left unlinked rather than
guessed at.

The report is included as `gaps` on `GET /verification/{run_id}` only when the
run is `COMPLETED`. A run that did not finish has no verdict worth planning
from.

## 3. Re-planning from gaps

`POST /api/v1/assignments/{id}/plans/regenerate` accepts an optional
`verification_run_id`. The server:

1. loads the run through workspace membership (cross-tenant ids are 404);
2. requires the run to belong to the same assignment;
3. requires `status == COMPLETED`;
4. builds the gap report and refuses with `409 NO_VERIFICATION_GAPS` when
   nothing is actionable;
5. rejects `scope=MILESTONES`, which re-derives checkpoints only and cannot add
   remediation tasks.

Client-supplied scores or verdicts are not accepted anywhere in this path.

`apply_remediation` in `app/modules/planning/remediation.py` then appends
deterministic tasks to the winning plan candidate (model output or fallback):

* one task per actionable criterion/finding/requirement, capped at
  `MAX_REMEDIATION_TASKS = 8`;
* keys use the plan-local `X#` namespace so they cannot collide with planner
  `T#` or student `U#` tasks;
* `type = REVISE`, a 45–60 minute estimate labelled like every other estimate;
* `related_requirements` names the contract key behind the gap, so the task is
  traceable to `REQ-###`;
* every acceptance criterion is "a new verification run no longer reports
  this" — the loop's own success condition;
* dependencies point at existing tasks that already target the same
  requirements, so graph order stays valid;
* a `Close verification gaps` milestone and a `Re-run verification` point are
  added when the plan has room for them.

The augmented plan is revalidated as a whole graph. If it cannot absorb the
tasks, the generation fails explicitly rather than persisting an invalid plan.

## 4. Versioning and approval

Re-planning never edits an approved version. It creates version `N + 1` with:

* `trigger = VERIFICATION`;
* `source_verification_run_id` pointing at the run (`ON DELETE SET NULL`, so
  removing verification history cannot delete a student's plan);
* a bounded `remediation` payload in the plan JSON recording the run, verdict,
  gap count, added task keys, criteria and requirement codes.

The new version is `READY_FOR_REVIEW`. The agent runtime still requires human
approval, and the previous version remains readable and unchanged. The UI shows
a provenance banner on the plan and a "Re-plan from these gaps" action on the
verification report.

## Honesty rules

* No new score, grade or weighted total is produced by the loop; numbers come
  from persisted validator/rubric output.
* `UNVERIFIED` is never converted into failure or into remediation work.
* A gap with no contract requirement is still visible but not presented as
  linked work.
* Re-planning is additive: model output is not rewritten or credited with
  remediation it did not propose.
* Verification failure still cannot change an agent run's terminal status; the
  loop only reads settled runs.

## Known limitations

* Only gaps that name a `REQ-###` code found in the latest analysis can be
  linked to plan tasks; free-text criteria remain visible but unlinked.
* Re-planning needs an analysis and a plan to exist. It does not create the
  first plan.
* Remediation is capped at eight tasks and reuses the plan task limit; a large
  gap set is prioritised by weight/severity, not exhausted.
* No AI-assisted gap interpretation is performed. This is deliberate: the loop
  acts only on checks whose output is already persisted and reproducible.

## Tests

`apps/api/tests/test_learning_loop.py` covers artifact promotion and
supersession, `UNVERIFIED ≠ failure`, `REQ-### → R#` mapping, completed-run
gating, cross-assignment and cross-tenant refusal, `MILESTONES` refusal,
graph-valid remediation, task-key namespacing, version immutability and the
remediation payload. Frontend tests cover gap rendering, the absence of
`UNVERIFIED` items from remediation, the request shape (run id only, no scores)
and the plan provenance banner.
