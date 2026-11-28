# ML Intelligence Layer

A small, honest prediction layer over the task history the product already records. It answers two
questions about a plan task — *how long might this take?* and *how likely is it to fail?* — and it
does so only when the data behind the answer is real.

This is deliberately not "AI everywhere". Most of StudyOS is deterministic or LLM-backed; this layer
adds a third, narrower thing: a statistical/trained estimator with provenance, uncertainty and
outcome tracking.

## Capability classification

| Capability | Mechanism | Status |
| --- | --- | --- |
| Task duration estimate | Median of completed tasks of the same type, per workspace | Serving |
| Task duration model | Linear regression over the task feature contract, trained offline | Serves only after promotion |
| Task failure estimate | Wilson-bounded failure rate of the same task type | Serving, **only if failures exist** |
| Task failure model | Logistic regression over the same features | Gate exists; no model until failures exist |
| Model-tier advice | Measured success rates per tier, per assignment category | Serving, `AUTO` mode only |
| Everything else in the product | Rules, deterministic engines, LLM generation | Unchanged |

A baseline is not a model. The UI labels each estimate with its source, and the API never upgrades a
baseline to "model" in its own description.

## What the real database said

Before designing the layer, the local database was audited read-only. At implementation time it
held 89 assignments, 52 plans, 52 runs, 930 task executions, 28 verification runs and 106
conversations.

The important finding was not the row count but the labels:

- all 930 executions were `SUCCESS`, with no tool invocations — they came from the deterministic
  mock runtime, so their durations are not representative of real model work;
- the failure model had **zero positives**, so it must stay awaiting data rather than fit a
  classifier that cannot learn anything;
- there were no completed/failed runs per tier for the same assignment category, so measured model
  routing could not honestly change a decision yet.

The layer therefore ships with the plumbing, the gates and the baselines, and says "awaiting data"
for the parts the data cannot support. Nothing in this phase fabricates a training set or reports an
accuracy that was not measured on held-out rows.

## Data model

Migration `0020_ml_intelligence` adds four tables:

- `ml_datasets` — one immutable training snapshot: label definition, split description, row and
  group counts. **Workspace-scoped.**
- `ml_models` — a versioned artifact plus its holdout metrics, baseline comparison, dataset id and
  gate result. **Workspace-scoped.** Only `PRODUCTION` serves.
- `ml_predictions` — the feature snapshot *as computed at inference time*, plus source, model
  version, feature version, payload, latency and confidence. `run_id` is intentionally not a foreign
  key: training history must outlive a deleted run. `workspace_id` cascades, because the workspace
  is the retention boundary.
- `ml_outcomes` — one measured result per prediction (`RESOLVED` or `VOID`). `VOID` means the task
  was never attempted; a cancelled run says nothing about task difficulty and must not become a
  failure label.

Both datasets and models carry `workspace_id` so one tenant's learned behaviour can never serve
another's students. The read API filters the registry to workspaces the caller belongs to.

## Feature contract

`app/modules/intelligence/features.py` defines a stable, versioned vector
(`FEATURE_VERSION = "task-features-v1"`). It includes only structural task facts:

- task type (one-hot), priority, effort band, position in the plan, plan size;
- estimated minutes (`minutes_mid`, `minutes_span`) and an explicit `minutes_missing` flag;
- counts of requirement/deliverable/predecessor links, acceptance criteria and resources;
- description length (log-scaled), whether a verification method exists, whether the student wrote
  the task;
- days until the assignment deadline and a `deadline_missing` flag.

It deliberately excludes names, email addresses, demographics, free-text content and any other
personal attribute. Missing minutes are flagged rather than silently imputed as zero; the effort
band is used only when it is a real estimate.

Every prediction stores the exact feature snapshot it used. Training reads those snapshots, which is
what stops the serving and training definitions from drifting apart.

## Baselines

`baselines.py` answers even when no model exists:

- **Duration:** median of the last completed tasks of that type, with a minimum sample
  (`MIN_DURATION_SAMPLES`) and a range derived from the observed spread. Fewer samples means no
  estimate, not a confident guess.
- **Failure:** observed failure rate with a Wilson interval, and only when at least one failure was
  observed. All-success history yields no failure estimate, because "0% from zero events" is not
  evidence.

## Training and the promotion gate

`python -m app.modules.intelligence.train --workspace-id <uuid> [--register] [--promote]`

Training is offline and workspace-scoped. It:

1. reads resolved predictions and their outcomes for that workspace (never another tenant's);
2. splits temporally **and by run** — every task from one run is on one side — so a run's easy tasks
   cannot leak into training while its hard tasks land in the holdout;
3. fits a scikit-learn `LinearRegression` or `LogisticRegression` and compares it with the same
   baseline that serves in production, on the same held-out rows;
4. passes the gate only if the improvement is real:
   - duration: at least 5% lower MAE than the type-median baseline;
   - failure: at least 10 training positives and 3 holdout positives, AUC ≥ 0.60, and at least 5%
     better Brier score than the base rate;
5. writes a framework-independent JSON artifact (`linear-v1`) and registers the model as
   `VALIDATED`; `--promote` is a separate act.

The artifact carries the fitted coefficients, the standardisation parameters, the residual spread
for regression, and the diagonal of the coefficient covariance for classification. A classifier's
served interval is the delta-method interval on the linear predictor, mapped through the logistic
link; it is approximate because only the covariance diagonal is stored. When no covariance was
recorded, no interval is shown — the code does not invent one.

The artifact is plain JSON — coefficients, means, scales, intercept, residual spread — not a pickle.
Serving never imports scikit-learn, never executes content from disk, and can be re-implemented in
another language.

Artifacts are stored under `<artifact-dir>/<workspace-id>/<task>/v<version>.json`, so the same
version number in two workspaces cannot collide.

## Serving and fallback

`orchestrator.py` is the only inference path. For each task it:

1. validates the feature vector;
2. loads only a `PRODUCTION` model for **this workspace**;
3. validates the artifact's task, feature version and output shape;
4. falls back to the deterministic baseline if the artifact is missing, corrupt, stale or for the
   wrong task — and records the result with `source=BASELINE`;
5. records the prediction with provenance, latency and uncertainty.

Every failure path is caught and logged. A prediction is an enhancement; it can never fail a run,
change task ordering, bypass a tool permission, or override a verification requirement. The runtime
still decides what to do.

## Prediction loop

- When a run starts, `record_run_predictions` writes one duration and one failure prediction per
  plan task. It is idempotent per run and does nothing when `ML_ENABLED` is false.
- When a run reaches a terminal status, `resolve_run_outcomes` attaches the final execution's
  measured duration and success to each prediction, or marks it `VOID` if the task was never
  attempted.
- The UI reads recorded predictions for the most recent run. If there are none it shows the
  backend's explicit reason; it never renders a placeholder.

`GET /api/v1/intelligence/insights?assignment_id=...` and `GET /api/v1/intelligence/models` are
read-only and tenant-scoped.

## Measured model-routing advice

`routing.py` can outrank the deterministic complexity rule, but only under strict conditions:

- both tiers need at least 20 completed/failed runs for the same assignment category in the same
  workspace;
- advice applies only in `AUTO` mode; an explicit `FAST`/`DEEP` choice is never overridden;
- the advanced tier is chosen only when its success rate is more than 5 points higher;
- the cheaper tier is chosen only when it is at least as reliable **and** clears 90% absolute
  reliability;
- correctness overrides are untouched, and a read failure leaves the deterministic decision as it
  was.

## Privacy and user control

- No cross-tenant training or serving. Datasets, models and baselines are all workspace-scoped.
- No sensitive personal attributes are features (see the contract above).
- Predictions are labelled as estimates with source, model version, sample count and uncertainty.
- Insights can be disabled with `ML_INSIGHTS_ENABLED=false`; recording can be disabled with
  `ML_ENABLED=false`.
- There is no hidden personalisation: the layer models task structure and observed execution, and
  the student can see the provenance of every estimate.

## Known limits (stated, not hidden)

- **The failure model is awaiting data.** No observed failures means no classifier. The baseline
  deliberately declines too.
- **Local duration labels are not representative.** The local database's 930 executions came from
  the deterministic mock runtime. The duration model has been exercised end to end on synthetic
  signal in an isolated database, but its numbers are not a claim about real student work.
- **No pretrained model ships with the repository.** A workspace trains from its own recorded
  outcomes; until then the baseline answers, and until the baseline has samples the panel says
  there are no estimates.
- **Model routing is measured advice, not a learned policy.** It is a statistical comparison with
  fixed thresholds, and it does not replace the deterministic router.
- **A classifier's interval is approximate.** It comes from the diagonal of the coefficient
  covariance, so it ignores correlation between coefficients. It is labelled as an estimate, and a
  missing covariance produces no interval rather than a fabricated one.
- **Retraining is an operator action.** There is no automatic scheduled retrain; a future scheduler
  can call the same CLI.

## Tests

- `apps/api/tests/test_intelligence.py` — features, artifact validation, baseline behaviour,
  leakage-safe splitting, gate rejection on noise, registry lifecycle and workspace scoping,
  orchestrator fallback, API provenance and tenant isolation, prediction/outcome idempotence,
  routing-advice constraints.
- `apps/api/tests/test_agent_runtime.py::test_a_run_records_ml_predictions_and_resolves_their_outcomes`
  — the real run lifecycle records estimates and resolves them.
- `apps/api/tests/test_migrations.py` — `0020` is exercised through real Alembic migrations.
- `apps/web/tests/unit/intelligence-panel.test.tsx` — recorded estimates, explicit unavailable
  reason, and read failure.
- `apps/web/tests/unit/api.test.ts` — the insights request path.

The suite proves the pipeline, the gate and the failure behaviour. It does not claim model quality:
quality is whatever the holdout metrics in `ml_models.metrics` say, for the workspace that trained.
