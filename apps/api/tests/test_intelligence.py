"""ML intelligence layer: features, serving, training, registry and API.

The tests deliberately separate three claims:

* the pipeline and artifact are deterministic and reject incompatible input;
* the training gate refuses a model that does not beat its baseline;
* the API returns recorded predictions, never a placeholder, and is tenant-safe.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.ai.registry import ModelSelection
from app.models import (
    AcademicWorkPlan,
    AgentRun,
    AgentTaskExecution,
    Assignment,
    Course,
    MLModel,
    MLOutcome,
    MLPrediction,
    PlanTask,
    User,
    Workspace,
    WorkspaceMember,
)
from app.models.enums import (
    AgentExecutionStatus,
    AgentRunStatus,
    AIMode,
    AssignmentStatus,
    ComplexityLevel,
    MLModelStatus,
    MLTask,
    ModelTier,
    PredictionSource,
    WorkspaceRole,
)
from app.modules.intelligence import reset_orchestrators
from app.modules.intelligence.artifact import (
    ArtifactError,
    LinearArtifact,
    load_artifact,
    write_artifact,
)
from app.modules.intelligence.baselines import (
    MIN_DURATION_SAMPLES,
    DurationBaseline,
    FailureBaseline,
    wilson_interval,
)
from app.modules.intelligence.datasets import TrainingRow, split_rows
from app.modules.intelligence.features import (
    FEATURE_NAMES,
    FEATURE_VERSION,
    TaskFeatureInput,
    build_features,
    validate_features,
)
from app.modules.intelligence.orchestrator import (
    ArtifactCache,
    IntelligenceOrchestrator,
    load_production_models,
    record_run_predictions,
    resolve_run_outcomes,
)
from app.modules.intelligence.registry import (
    RegistryError,
    production_model,
    register_model,
    transition,
)
from app.modules.intelligence.routing import (
    RoutingAdvice,
    apply_measured_advice,
)
from app.modules.intelligence.training import train_task
from sqlalchemy import select

# ---------------------------------------------------------------------------
# Feature pipeline
# ---------------------------------------------------------------------------


def _sample_input(**overrides: object) -> TaskFeatureInput:
    values: dict[str, object] = {
        "task_type": "WRITE",
        "priority": "MEDIUM",
        "effort": "MEDIUM",
        "position": 1,
        "plan_task_count": 4,
        "min_minutes": 30,
        "max_minutes": 60,
        "requirement_links": 2,
        "deliverable_links": 1,
        "predecessor_links": 1,
        "acceptance_criteria": 2,
        "resources": 1,
        "description_chars": 200,
        "has_verification_method": True,
        "user_authored": False,
        "days_to_deadline": 5.0,
    }
    values.update(overrides)
    return TaskFeatureInput(**values)  # type: ignore[arg-type]


class TestFeatures:
    def test_vector_is_ordered_and_one_hot(self) -> None:
        features = build_features(_sample_input())
        assert list(features) == list(FEATURE_NAMES)
        assert features["minutes_mid"] == 45.0
        assert features["minutes_span"] == 30.0
        assert features["type_WRITE"] == 1.0
        assert features["type_READ"] == 0.0
        assert validate_features(features) == []

    def test_unknown_minutes_are_flagged_not_zero_imputed(self) -> None:
        features = build_features(
            _sample_input(min_minutes=None, max_minutes=None, effort="UNKNOWN")
        )
        assert features["minutes_missing"] == 1.0
        assert features["minutes_mid"] == 0.0

    def test_effort_band_is_a_real_estimate(self) -> None:
        features = build_features(_sample_input(min_minutes=None, max_minutes=None, effort="HIGH"))
        assert features["minutes_missing"] == 0.0
        assert features["minutes_mid"] == 240.0

    def test_validation_rejects_non_finite(self) -> None:
        features = build_features(_sample_input())
        features["minutes_mid"] = math.nan
        assert any("not finite" in problem for problem in validate_features(features))


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


def _artifact(task: MLTask = MLTask.TASK_DURATION) -> LinearArtifact:
    dimensions = len(FEATURE_NAMES)
    return LinearArtifact(
        task=task.value,
        feature_version=FEATURE_VERSION,
        feature_names=FEATURE_NAMES,
        mean=tuple(0.0 for _ in range(dimensions)),
        scale=tuple(1.0 for _ in range(dimensions)),
        coefficients=tuple(1.0 if name == "minutes_mid" else 0.0 for name in FEATURE_NAMES),
        intercept=10.0,
        output="regression" if task is MLTask.TASK_DURATION else "classification",
        residual_std=5.0,
        training_rows=100,
    )


class TestArtifact:
    def test_round_trip_and_prediction(self, tmp_path: Path) -> None:
        path = tmp_path / "m.json"
        write_artifact(path, _artifact())
        loaded = load_artifact(path, expected_task=MLTask.TASK_DURATION)
        prediction = loaded.predict_one(build_features(_sample_input()))
        assert prediction == pytest.approx(55.0)
        assert loaded.residual_std == 5.0

    def test_wrong_task_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "m.json"
        write_artifact(path, _artifact())
        with pytest.raises(ArtifactError):
            load_artifact(path, expected_task=MLTask.TASK_FAILURE)

    def test_stale_feature_version_is_refused(self, tmp_path: Path) -> None:
        artifact = _artifact()
        payload = artifact.to_json()
        payload["feature_version"] = "task-features-v0"
        path = tmp_path / "m.json"
        path.write_text(__import__("json").dumps(payload))
        loaded = load_artifact(path)
        with pytest.raises(ArtifactError):
            loaded.predict_one(build_features(_sample_input()))

    def test_missing_file_is_an_artifact_error(self, tmp_path: Path) -> None:
        with pytest.raises(ArtifactError):
            load_artifact(tmp_path / "absent.json")

    def test_classifier_interval_is_recorded_not_invented(self) -> None:
        artifact = _artifact(MLTask.TASK_FAILURE)
        features = build_features(_sample_input())
        point, low, high = artifact.predict_interval(features)
        assert (low, high) == (point, point), "no variance recorded means no interval"

        with_variance = LinearArtifact(
            task=artifact.task,
            feature_version=artifact.feature_version,
            feature_names=artifact.feature_names,
            mean=artifact.mean,
            scale=artifact.scale,
            coefficients=tuple(
                0.05 if name == "minutes_mid" else 0.0 for name in FEATURE_NAMES
            ),
            intercept=-2.0,
            output=artifact.output,
            coefficient_variance=tuple(
                0.01 if name == "minutes_mid" else 0.0 for name in FEATURE_NAMES
            ),
        )
        point, low, high = with_variance.predict_interval(features)
        assert low < point < high
        assert 0.0 <= low <= high <= 1.0


# ---------------------------------------------------------------------------
# Baselines
# ---------------------------------------------------------------------------


class TestBaselines:
    def test_duration_median_requires_enough_samples(self) -> None:
        few = [(("WRITE"), 10.0 * 60_000)] * (MIN_DURATION_SAMPLES - 1)
        assert DurationBaseline.from_history(few).predict("WRITE") is None

        enough = [("WRITE", minutes * 60_000) for minutes in (10, 20, 30, 40, 50)]
        estimate = DurationBaseline.from_history(enough).predict("WRITE")
        assert estimate is not None
        assert estimate.minutes == 30.0
        assert estimate.low_minutes <= estimate.minutes <= estimate.high_minutes

    def test_failure_baseline_declines_without_observed_failures(self) -> None:
        successes = [("WRITE", False)] * 100
        assert FailureBaseline.from_history(successes).predict("WRITE") is None

    def test_failure_baseline_reports_a_rate_with_positives(self) -> None:
        observations = [("WRITE", index % 5 == 0) for index in range(50)]
        estimate = FailureBaseline.from_history(observations).predict("WRITE")
        assert estimate is not None
        assert estimate.probability == pytest.approx(0.2)
        assert estimate.positives == 10

    def test_wilson_interval_stays_in_bounds(self) -> None:
        low, high = wilson_interval(0, 10)
        assert 0.0 <= low <= high <= 1.0


# ---------------------------------------------------------------------------
# Splitting and training
# ---------------------------------------------------------------------------


def _rows(*, signal: bool, count: int = 120, groups: int = 12) -> list[TrainingRow]:
    rows: list[TrainingRow] = []
    start = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(count):
        minutes = 20 + (index % 10) * 10
        features = build_features(
            _sample_input(min_minutes=minutes, max_minutes=minutes + 10)
        )
        # The negative case is a constant label: a constant baseline has zero
        # error, so no model can honestly claim an improvement over it.
        label = float(minutes) if signal else 60.0
        rows.append(
            TrainingRow(
                features=features,
                label=label,
                group=f"run-{index % groups}",
                created_at=start + timedelta(minutes=index),
            )
        )
    return rows


def _binary_rows(count: int = 80, positives: int = 0) -> list[TrainingRow]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows: list[TrainingRow] = []
    for index in range(count):
        rows.append(
            TrainingRow(
                features=build_features(_sample_input()),
                label=1.0 if index < positives else 0.0,
                group=f"run-{index % 8}",
                created_at=start + timedelta(minutes=index),
            )
        )
    return rows


def _binary_signal_rows(count: int = 120, groups: int = 12) -> list[TrainingRow]:
    rows: list[TrainingRow] = []
    start = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(count):
        links = index % 5
        rows.append(
            TrainingRow(
                features=build_features(_sample_input(requirement_links=links)),
                label=1.0 if links >= 3 else 0.0,
                group=f"run-{index % groups}",
                created_at=start + timedelta(minutes=index),
            )
        )
    return rows


class TestSplittingAndTraining:
    def test_split_keeps_a_group_on_one_side(self) -> None:
        result = split_rows(_rows(signal=True))
        train_groups = {row.group for row in result.train}
        test_groups = {row.group for row in result.test}
        assert train_groups.isdisjoint(test_groups)
        assert result.train and result.test

    def test_a_real_signal_passes_the_duration_gate(self) -> None:
        outcome = train_task(MLTask.TASK_DURATION, split_rows(_rows(signal=True)))
        assert outcome.gate_passed, outcome.reasons
        assert outcome.artifact is not None
        assert outcome.metrics["relative_improvement_over_baseline"] > 0.05

    def test_noise_fails_the_duration_gate(self) -> None:
        outcome = train_task(MLTask.TASK_DURATION, split_rows(_rows(signal=False)))
        assert not outcome.gate_passed
        assert outcome.artifact is None

    def test_failure_training_refuses_without_positives(self) -> None:
        split = split_rows(_binary_rows(positives=0))
        outcome = train_task(MLTask.TASK_FAILURE, split)
        assert not outcome.gate_passed
        assert outcome.artifact is None
        assert any("failure examples" in reason for reason in outcome.reasons)

    def test_a_real_failure_signal_passes_the_gate_with_an_interval(self) -> None:
        outcome = train_task(MLTask.TASK_FAILURE, split_rows(_binary_signal_rows()))
        assert outcome.gate_passed, outcome.reasons
        assert outcome.artifact is not None
        assert outcome.artifact.coefficient_variance
        point, low, high = outcome.artifact.predict_interval(
            build_features(_sample_input(requirement_links=4))
        )
        assert 0.0 <= low <= point <= high <= 1.0


# ---------------------------------------------------------------------------
# Registry lifecycle
# ---------------------------------------------------------------------------


async def _workspace_id(db_session) -> uuid.UUID:
    user = User(email=f"reg-{uuid.uuid4().hex[:8]}@example.com", name="Reg", password_hash="x")
    db_session.add(user)
    await db_session.flush()
    workspace = Workspace(name="Registry", owner_id=user.id)
    db_session.add(workspace)
    await db_session.flush()
    return workspace.id


@pytest.mark.asyncio
class TestRegistry:
    async def test_ungated_model_cannot_be_promoted(self, db_session) -> None:
        model = await register_model(
            db_session,
            workspace_id=await _workspace_id(db_session),
            task=MLTask.TASK_DURATION,
            artifact_path="task_duration/v1.json",
            feature_version=FEATURE_VERSION,
            metrics={},
            baselines={},
            gate_passed=False,
            dataset_id=None,
        )
        assert model.status == MLModelStatus.EXPERIMENTAL.value
        with pytest.raises(RegistryError):
            await transition(db_session, model, MLModelStatus.PRODUCTION)

    async def test_promotion_deprecates_the_previous_version(self, db_session) -> None:
        workspace_id = await _workspace_id(db_session)
        first = await register_model(
            db_session,
            workspace_id=workspace_id,
            task=MLTask.TASK_DURATION,
            artifact_path="task_duration/v1.json",
            feature_version=FEATURE_VERSION,
            metrics={},
            baselines={},
            gate_passed=True,
            dataset_id=None,
        )
        second = await register_model(
            db_session,
            workspace_id=workspace_id,
            task=MLTask.TASK_DURATION,
            artifact_path="task_duration/v2.json",
            feature_version=FEATURE_VERSION,
            metrics={},
            baselines={},
            gate_passed=True,
            dataset_id=None,
        )
        await transition(db_session, first, MLModelStatus.PRODUCTION)
        await transition(db_session, second, MLModelStatus.PRODUCTION)
        await db_session.flush()
        refreshed = await db_session.get(MLModel, first.id)
        assert refreshed is not None
        assert refreshed.status == MLModelStatus.DEPRECATED.value
        assert second.status == MLModelStatus.PRODUCTION.value

    async def test_production_is_workspace_scoped(self, db_session) -> None:
        ours = await _workspace_id(db_session)
        theirs = await _workspace_id(db_session)
        model = await register_model(
            db_session,
            workspace_id=ours,
            task=MLTask.TASK_DURATION,
            artifact_path="task_duration/v1.json",
            feature_version=FEATURE_VERSION,
            metrics={},
            baselines={},
            gate_passed=True,
            dataset_id=None,
        )
        await transition(db_session, model, MLModelStatus.PRODUCTION)
        assert (
            await production_model(db_session, MLTask.TASK_DURATION, workspace_id=ours)
            is not None
        )
        assert (
            await production_model(db_session, MLTask.TASK_DURATION, workspace_id=theirs)
            is None
        )
        assert await load_production_models(db_session, workspace_id=theirs) == {}


# ---------------------------------------------------------------------------
# Orchestrator serving and fallback
# ---------------------------------------------------------------------------


class TestOrchestratorServing:
    def test_invalid_artifact_falls_back_to_baseline(self, tmp_path: Path) -> None:
        orchestrator = IntelligenceOrchestrator(ArtifactCache(tmp_path))
        baselines = [
            ("WRITE", minutes * 60_000) for minutes in (10, 20, 30, 40, 50)
        ]
        model = SimpleNamespace(
            id=uuid.uuid4(),
            status=MLModelStatus.PRODUCTION.value,
            artifact_kind="linear-v1",
            version=1,
            task=MLTask.TASK_DURATION.value,
            artifact_path=str(tmp_path / "missing.json"),
        )
        result = orchestrator.predict_duration(
            build_features(_sample_input()),
            task_type="WRITE",
            baseline=DurationBaseline.from_history(baselines),
            model=model,  # type: ignore[arg-type]
        )
        assert result is not None
        assert result.source is PredictionSource.BASELINE
        assert result.model_id is None
        assert result.payload["minutes"] == 30.0


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


async def _seed_workspace(client, db_session) -> tuple[str, uuid.UUID, uuid.UUID, User]:
    email = f"ml-{uuid.uuid4().hex[:8]}@example.com"
    await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "Password123!", "name": "ML"},
    )
    user = (await db_session.execute(select(User).where(User.email == email))).scalar_one()
    workspace = Workspace(name=f"ML-{uuid.uuid4().hex[:6]}", owner_id=user.id)
    db_session.add(workspace)
    await db_session.flush()
    db_session.add(
        WorkspaceMember(
            workspace_id=workspace.id, user_id=user.id, role=WorkspaceRole.OWNER.value
        )
    )
    course = Course(
        workspace_id=workspace.id, code=f"ML{uuid.uuid4().hex[:4]}", name="ML"
    )
    db_session.add(course)
    await db_session.flush()
    assignment = Assignment(
        workspace_id=workspace.id,
        course_id=course.id,
        title="ML fixture",
        status=AssignmentStatus.DRAFT.value,
    )
    db_session.add(assignment)
    await db_session.flush()
    return email, workspace.id, assignment.id, user


async def _seed_plan_run(
    db_session, assignment_id: uuid.UUID
) -> tuple[AcademicWorkPlan, AgentRun, PlanTask]:
    plan = AcademicWorkPlan(
        assignment_id=assignment_id,
        title="Plan",
        payload={},
    )
    db_session.add(plan)
    await db_session.flush()
    task = PlanTask(
        plan_id=plan.id,
        key="T1",
        title="Draft the essay",
        type="WRITE",
        position=1,
        estimated_effort="MEDIUM",
    )
    db_session.add(task)
    run = AgentRun(
        assignment_id=assignment_id,
        plan_id=plan.id,
        status=AgentRunStatus.RUNNING.value,
    )
    db_session.add(run)
    await db_session.flush()
    return plan, run, task


@pytest.mark.asyncio
class TestIntelligenceApi:
    async def test_insights_return_recorded_predictions_with_provenance(
        self, client, db_session
    ) -> None:
        _email, workspace_id, assignment_id, _user = await _seed_workspace(client, db_session)
        _plan, run, task = await _seed_plan_run(db_session, assignment_id)
        features = build_features(_sample_input())
        db_session.add_all(
            [
                MLPrediction(
                    workspace_id=workspace_id,
                    task=MLTask.TASK_DURATION.value,
                    subject_id=task.id,
                    run_id=run.id,
                    source=PredictionSource.BASELINE.value,
                    model_version="baseline-v1:type-median",
                    feature_version=FEATURE_VERSION,
                    features=features,
                    prediction={
                        "kind": "DURATION_MINUTES",
                        "minutes": 42.0,
                        "low_minutes": 20.0,
                        "high_minutes": 70.0,
                        "sample_count": 12,
                    },
                ),
                MLPrediction(
                    workspace_id=workspace_id,
                    task=MLTask.TASK_FAILURE.value,
                    subject_id=task.id,
                    run_id=run.id,
                    source=PredictionSource.BASELINE.value,
                    confidence=0.7,
                    model_version="baseline-v1:type-rate",
                    feature_version=FEATURE_VERSION,
                    features=features,
                    prediction={
                        "kind": "FAILURE_PROBABILITY",
                        "probability": 0.3,
                        "low": 0.1,
                        "high": 0.5,
                        "predicted_failure": False,
                        "sample_count": 30,
                    },
                ),
            ]
        )
        await db_session.flush()

        response = await client.get(
            "/api/v1/intelligence/insights", params={"assignment_id": str(assignment_id)}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["available"] is True
        assert body["run_id"] == str(run.id)
        assert len(body["tasks"]) == 1
        insight = body["tasks"][0]
        assert insight["task_key"] == "T1"
        assert insight["duration"]["minutes"] == 42.0
        assert insight["duration"]["source"] == "BASELINE"
        assert "baseline-v1" in insight["duration"]["model_version"]
        assert insight["failure"]["probability"] == 0.3
        assert insight["failure"]["low"] == 0.1
        assert insight["failure"]["high"] == 0.5
        assert insight["failure"]["predicted_failure"] is False

    async def test_insights_are_isolated_between_workspaces(self, client, db_session) -> None:
        _email, _workspace_id, assignment_id, _user = await _seed_workspace(client, db_session)
        await client.post(
            "/api/v1/auth/register",
            json={"email": "other@example.com", "password": "Password123!", "name": "Other"},
        )
        # The client now carries the second user's cookie.
        response = await client.get(
            "/api/v1/intelligence/insights", params={"assignment_id": str(assignment_id)}
        )
        assert response.status_code == 404

    async def test_no_run_returns_an_explicit_reason(self, client, db_session) -> None:
        _email, _workspace_id, assignment_id, _user = await _seed_workspace(client, db_session)
        response = await client.get(
            "/api/v1/intelligence/insights", params={"assignment_id": str(assignment_id)}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["available"] is False
        assert body["reason"]
        assert body["tasks"] == []


# ---------------------------------------------------------------------------
# Recording predictions and resolving outcomes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestPredictionLoop:
    async def test_predictions_are_recorded_once_and_outcomes_resolve(
        self, db_session, tmp_path: Path
    ) -> None:
        user = User(
            email=f"loop-{uuid.uuid4().hex[:8]}@example.com",
            name="Loop",
            password_hash="x",
        )
        db_session.add(user)
        await db_session.flush()
        workspace = Workspace(name="Loop", owner_id=user.id)
        db_session.add(workspace)
        await db_session.flush()
        course = Course(workspace_id=workspace.id, code="L1", name="Loop")
        db_session.add(course)
        await db_session.flush()
        assignment = Assignment(
            workspace_id=workspace.id, course_id=course.id, title="Loop"
        )
        db_session.add(assignment)
        await db_session.flush()
        plan, run, task = await _seed_plan_run(db_session, assignment.id)

        # Five tasks of the same type, each completed once, so the duration
        # baseline has the minimum sample it needs to answer at all.
        tasks = [task]
        for index in range(2, 6):
            extra = PlanTask(
                plan_id=plan.id,
                key=f"T{index}",
                title=f"Task {index}",
                type="WRITE",
                position=index,
                estimated_effort="MEDIUM",
            )
            db_session.add(extra)
            tasks.append(extra)
        await db_session.flush()

        for index, each in enumerate(tasks):
            db_session.add(
                AgentTaskExecution(
                    run_id=run.id,
                    task_id=each.id,
                    task_key=each.key,
                    attempt=1,
                    status=AgentExecutionStatus.SUCCESS.value,
                    duration_ms=(10 + index * 10) * 60_000,
                )
            )
        await db_session.flush()

        reset_orchestrators()
        orchestrator = IntelligenceOrchestrator(ArtifactCache(tmp_path))
        written = await record_run_predictions(db_session, run, plan, orchestrator)
        assert written > 0
        again = await record_run_predictions(db_session, run, plan, orchestrator)
        assert again == 0

        prediction = await db_session.scalar(
            select(MLPrediction).where(MLPrediction.run_id == run.id)
        )
        assert prediction is not None

        resolved = await resolve_run_outcomes(db_session, run)
        assert resolved > 0
        again_resolved = await resolve_run_outcomes(db_session, run)
        assert again_resolved == 0
        outcome = await db_session.scalar(
            select(MLOutcome).where(MLOutcome.prediction_id == prediction.id)
        )
        assert outcome is not None
        assert outcome.status == "RESOLVED"
        assert outcome.actual["success"] is True


# ---------------------------------------------------------------------------
# Routing advice
# ---------------------------------------------------------------------------


class TestRoutingAdvice:
    def test_advice_is_ignored_for_an_explicit_mode(self) -> None:
        selection = ModelSelection(
            tier=ModelTier.EFFICIENT,
            model="cheap",
            reason="student asked for fast",
            confidence=1.0,
            complexity=ComplexityLevel.LOW,
            ai_mode=AIMode.FAST,
        )
        advice = RoutingAdvice(
            category="ESSAY",
            recommended_tier=ModelTier.ADVANCED,
            reason="measured",
            confidence=0.9,
            performance={},
        )
        registry = SimpleNamespace(model_for=lambda tier: tier.value)
        assert apply_measured_advice(selection, advice, registry) is selection  # type: ignore[arg-type]

    def test_advice_changes_auto_selection(self) -> None:
        selection = ModelSelection(
            tier=ModelTier.EFFICIENT,
            model="cheap",
            reason="complexity rule",
            confidence=0.6,
            complexity=ComplexityLevel.LOW,
            ai_mode=AIMode.AUTO,
        )
        advice = RoutingAdvice(
            category="ESSAY",
            recommended_tier=ModelTier.ADVANCED,
            reason="advanced succeeded more often",
            confidence=0.8,
            performance={},
        )
        registry = SimpleNamespace(model_for=lambda tier: "advanced-model")
        updated = apply_measured_advice(selection, advice, registry)  # type: ignore[arg-type]
        assert updated.tier is ModelTier.ADVANCED
        assert updated.model == "advanced-model"
        assert "Measured outcomes" in updated.reason
