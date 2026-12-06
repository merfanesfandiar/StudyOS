"""Phase 12: the verification learning loop.

Covers the three links that make the loop real rather than cosmetic:

* a completed agent run's drafts become the active artifacts verification reads;
* a completed verification run projects its persisted verdicts into structured gaps,
  keeping ``UNVERIFIED`` distinct from ``FAILED``;
* re-planning from those gaps adds traceable remediation tasks, new version,
  human approval still required.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from app.models import (
    AgentArtifact,
    AgentRun,
    Assignment,
    AssignmentRequirement,
    Course,
    RequirementVerification,
    RubricEvaluation,
    User,
    VerificationFinding,
    VerificationRun,
)
from app.modules.verification import service as verification_service
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import register_user

DESCRIPTION = (
    "Write a 1500-word argument on a topic of your choice, with at least five "
    "peer-reviewed sources. Submit the report as a PDF."
)


async def _prepared_assignment(
    client: AsyncClient, db_session: AsyncSession, *, email: str | None = None
) -> tuple[dict, dict, dict]:
    """Register, create an assignment with requirements and criteria, analyze it."""
    email = email or f"loop-{uuid4().hex[:8]}@example.com"
    await register_user(client, email)
    user = (await db_session.execute(select(User).where(User.email == email))).scalar_one()

    course = await client.post(
        "/api/v1/courses", json={"name": "Writing", "code": f"WR{uuid4().hex[:4]}"}
    )
    assert course.status_code == 201, course.text
    assignment = await client.post(
        "/api/v1/assignments",
        json={
            "course_id": course.json()["id"],
            "title": "Verified report",
            "description": DESCRIPTION,
            "deadline": (datetime.now(UTC) + timedelta(days=21)).isoformat(),
        },
    )
    assert assignment.status_code == 201, assignment.text
    row = assignment.json()
    requirement_ids: list[str] = []
    for requirement in (
        {"title": "Argue a position using peer-reviewed sources", "priority": "HIGH"},
        {"title": "Meet the five-source minimum", "priority": "CRITICAL"},
    ):
        created = await client.post(
            f"/api/v1/assignments/{row['id']}/requirements", json=requirement
        )
        assert created.status_code == 201, created.text
        requirement_ids.append(created.json()["id"])

    linked = await client.post(
        f"/api/v1/assignments/{row['id']}/criteria",
        json={
            "title": "Argument quality",
            "description": "Evidence and reasoning for REQ-001.",
            "weight": 60,
        },
    )
    assert linked.status_code == 201, linked.text
    unlinked = await client.post(
        f"/api/v1/assignments/{row['id']}/criteria",
        json={
            "title": "Presentation polish",
            "description": "Formatting and clarity.",
            "weight": 40,
        },
    )
    assert unlinked.status_code == 201, unlinked.text

    analyzed = await client.post(f"/api/v1/assignments/{row['id']}/analysis", json={})
    assert analyzed.status_code == 200, analyzed.text
    return row, user, {"linked": linked.json(), "unlinked": unlinked.json()}


async def _plan(client: AsyncClient, assignment_id: str) -> dict:
    response = await client.post(f"/api/v1/assignments/{assignment_id}/plans", json={})
    assert response.status_code == 201, response.text
    return response.json()


async def _completed_run_with_gaps(
    db_session: AsyncSession,
    *,
    assignment: Assignment,
    linked: dict,
    unlinked: dict,
) -> VerificationRun:
    """Persist a completed verification run with one failed and one unverified criterion."""
    now = datetime.now(UTC)
    requirement = (
        (
            await db_session.execute(
                select(AssignmentRequirement)
                .where(AssignmentRequirement.assignment_id == assignment.id)
                .order_by(AssignmentRequirement.sequence)
            )
        )
        .scalars()
        .first()
    )
    assert requirement is not None

    run = VerificationRun(
        workspace_id=assignment.workspace_id,
        assignment_id=assignment.id,
        status="COMPLETED",
        scope_kind="FULL",
        trigger="MANUAL",
        verdict="PARTIAL",
        completion_percentage=50,
        started_at=now,
        finished_at=now,
        idempotency_key=f"gaps-{uuid4().hex[:10]}",
        summary_json={
            "verdict": "PARTIAL",
            "completion_percentage": 50,
            "limitations": ["A statement on citation quality could not be checked."],
            "rubric": {
                "scale": "NORMALISED_0_1",
                "estimated": True,
                "weighted_total": None,
                "ambiguities": [],
                "criteria": [
                    {
                        "criterion_id": linked["id"],
                        "title": linked["title"],
                        "weight": 60,
                        "status": "FAILED",
                        "score": 0.0,
                        "justification": "The linked requirement failed.",
                        "improvement": "Add evidence that satisfies REQ-001.",
                    },
                    {
                        "criterion_id": unlinked["id"],
                        "title": unlinked["title"],
                        "weight": 40,
                        "status": "UNVERIFIED",
                        "score": None,
                        "justification": "No evidence connects to this criterion.",
                        "improvement": "Produce verifiable evidence for this criterion.",
                    },
                ],
            },
        },
    )
    db_session.add(run)
    await db_session.flush()

    db_session.add(
        RequirementVerification(
            run_id=run.id,
            requirement_id=requirement.id,
            requirement_code="REQ-001",
            status="FAILED",
            explanation="No peer-reviewed source is cited for the central claim.",
        )
    )
    db_session.add(
        RubricEvaluation(
            run_id=run.id,
            criterion_id=UUID(linked["id"]),
            status="FAILED",
            score=0.0,
            justification="The linked requirement failed.",
            improvement="Add evidence that satisfies REQ-001.",
        )
    )
    db_session.add(
        RubricEvaluation(
            run_id=run.id,
            criterion_id=UUID(unlinked["id"]),
            status="UNVERIFIED",
            score=None,
            justification="No evidence connects to this criterion.",
            improvement="Produce verifiable evidence for this criterion.",
        )
    )
    db_session.add(
        VerificationFinding(
            run_id=run.id,
            validator_name="citation",
            level="DOMAIN",
            severity="CRITICAL",
            title="No peer-reviewed source cited",
            description="The central claim has no citation.",
            recommendation="Cite at least one peer-reviewed source for the claim.",
            requirement_codes=["REQ-001"],
            artifact_ids=[],
            heuristic=False,
        )
    )
    await db_session.flush()
    return run


@pytest.mark.asyncio
class TestArtifactActivation:
    async def test_completed_run_promotes_drafts_and_supersedes_the_previous_revision(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        row, _user, _criteria = await _prepared_assignment(client, db_session)
        assignment = await db_session.get(Assignment, UUID(row["id"]))

        run = AgentRun(
            assignment_id=assignment.id,
            status="COMPLETED",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        db_session.add(run)
        await db_session.flush()

        first = AgentArtifact(
            run_id=run.id,
            title="Report",
            artifact_type="REPORT",
            status="DRAFT",
            ownership="AGENT_OWNED",
            content="A draft.",
            revision=1,
        )
        db_session.add(first)
        await db_session.flush()

        assert await verification_service.activate_run_artifacts(run, db_session) == 1
        assert first.status == "ACTIVE"

        # A later run's revision of the same deliverable becomes active and the
        # previous one is preserved as history, not deleted.
        second_run = AgentRun(
            assignment_id=assignment.id,
            status="COMPLETED",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        db_session.add(second_run)
        await db_session.flush()
        second = AgentArtifact(
            run_id=second_run.id,
            title="Report",
            artifact_type="REPORT",
            status="DRAFT",
            ownership="AGENT_OWNED",
            content="A revised draft.",
            revision=1,
        )
        db_session.add(second)
        await db_session.flush()

        assert await verification_service.activate_run_artifacts(second_run, db_session) == 1
        assert second.status == "ACTIVE"
        assert first.status == "SUPERSEDED"

        visible = await verification_service.load_active_artifacts(assignment, db_session)
        assert [artifact.id for artifact in visible] == [second.id]


@pytest.mark.asyncio
class TestGapReport:
    async def test_gaps_distinguish_failed_from_unverified(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        row, _user, criteria = await _prepared_assignment(client, db_session)
        assignment = await db_session.get(Assignment, UUID(row["id"]))
        run = await _completed_run_with_gaps(
            db_session,
            assignment=assignment,
            linked=criteria["linked"],
            unlinked=criteria["unlinked"],
        )

        report = await verification_service.build_gap_report(run, db_session)

        assert report.has_actionable_gaps is True
        assert report.gap_count >= 2  # one criterion, one requirement, one finding
        actionable = [item for item in report.criteria if item.actionable]
        assert [item.title for item in actionable] == ["Argument quality"]
        unverified = [item for item in report.criteria if item.status == "UNVERIFIED"]
        assert unverified and unverified[0].actionable is False
        assert report.requirements[0].contract_key == "R1"
        assert report.requirements[0].actionable is True
        assert report.findings[0].severity == "CRITICAL"
        # No evidence is never turned into a failure.
        assert any("UNVERIFIED, not failed" in note for note in report.limitations)

    async def test_report_includes_gaps_for_a_completed_run(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        row, _user, criteria = await _prepared_assignment(client, db_session)
        assignment = await db_session.get(Assignment, UUID(row["id"]))
        run = await _completed_run_with_gaps(
            db_session,
            assignment=assignment,
            linked=criteria["linked"],
            unlinked=criteria["unlinked"],
        )
        report = await verification_service.build_run_report(run, db_session)
        assert report["gaps"]["has_actionable_gaps"] is True

    async def test_non_completed_run_cannot_be_planned_from(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        from app.core.errors import AppError

        row, _user, criteria = await _prepared_assignment(client, db_session)
        assignment = await db_session.get(Assignment, UUID(row["id"]))
        run = await _completed_run_with_gaps(
            db_session,
            assignment=assignment,
            linked=criteria["linked"],
            unlinked=criteria["unlinked"],
        )
        run.status = "RUNNING"
        await db_session.flush()

        with pytest.raises(AppError) as raised:
            await verification_service.build_gap_report(run, db_session)
        assert raised.value.code == "VERIFICATION_NOT_COMPLETED"

        report = await verification_service.build_run_report(run, db_session)
        assert "gaps" not in report


@pytest.mark.asyncio
class TestReplanFromVerification:
    async def test_replan_adds_traceable_remediation_and_keeps_the_old_version(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        row, _user, criteria = await _prepared_assignment(client, db_session)
        first = await _plan(client, row["id"])
        assignment = await db_session.get(Assignment, UUID(row["id"]))
        run = await _completed_run_with_gaps(
            db_session,
            assignment=assignment,
            linked=criteria["linked"],
            unlinked=criteria["unlinked"],
        )
        await db_session.commit()

        response = await client.post(
            f"/api/v1/assignments/{row['id']}/plans/regenerate",
            json={"verification_run_id": str(run.id), "force": True},
        )
        assert response.status_code == 201, response.text
        second = response.json()

        assert second["version"] == first["version"] + 1
        assert second["trigger"] == "VERIFICATION"
        assert second["source_verification_run_id"] == str(run.id)
        assert second["remediation"]["verification_run_id"] == str(run.id)
        assert second["remediation"]["task_keys"]
        assert second["remediation"]["gap_count"] >= 2

        # The unverified criterion is not turned into a remediation task.
        titles = [task["title"] for task in second["tasks"]]
        assert any("Argument quality" in title for title in titles)
        assert not any("Presentation polish" in title for title in titles)

        remediation_tasks = [
            task for task in second["tasks"] if task["title"].startswith("Close the gap on:")
        ]
        assert remediation_tasks
        assert remediation_tasks[0]["type"] == "REVISE"
        assert remediation_tasks[0]["related_requirements"] == ["R1"]
        assert second["remediation"]["requirement_codes"] == ["REQ-001"]

        keys = {task["key"] for task in second["tasks"]}
        for task in second["tasks"]:
            assert set(task["depends_on"]) <= keys
        assert any(
            milestone["title"] == "Close verification gaps" for milestone in second["milestones"]
        )
        assert any(
            point["title"] == "Re-run verification" for point in second["verification_points"]
        )

        # The previous version is untouched and still readable.
        old = await client.get(f"/api/v1/assignments/{row['id']}/plans/{first['id']}")
        assert old.status_code == 200
        assert old.json()["version"] == first["version"]
        assert old.json()["remediation"] is None

    async def test_verification_run_from_another_assignment_is_refused(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        row, _user, criteria = await _prepared_assignment(client, db_session)
        await _plan(client, row["id"])
        assignment = await db_session.get(Assignment, UUID(row["id"]))
        run = await _completed_run_with_gaps(
            db_session,
            assignment=assignment,
            linked=criteria["linked"],
            unlinked=criteria["unlinked"],
        )

        course = await db_session.get(Course, assignment.course_id)
        assert course is not None
        other = Assignment(
            workspace_id=assignment.workspace_id,
            course_id=course.id,
            title="Other assignment",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        db_session.add(other)
        await db_session.flush()
        run.assignment_id = other.id
        await db_session.flush()

        response = await client.post(
            f"/api/v1/assignments/{row['id']}/plans/regenerate",
            json={"verification_run_id": str(run.id), "force": True},
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "VERIFICATION_RUN_NOT_FOUND"

    async def test_a_run_without_actionable_gaps_is_refused(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        row, _user, criteria = await _prepared_assignment(client, db_session)
        await _plan(client, row["id"])
        assignment = await db_session.get(Assignment, UUID(row["id"]))
        run = await _completed_run_with_gaps(
            db_session,
            assignment=assignment,
            linked=criteria["linked"],
            unlinked=criteria["unlinked"],
        )
        run.verdict = "VERIFIED"
        await db_session.execute(
            VerificationFinding.__table__.delete().where(VerificationFinding.run_id == run.id)
        )
        await db_session.execute(
            RequirementVerification.__table__.delete().where(
                RequirementVerification.run_id == run.id
            )
        )
        rows = list(
            await db_session.scalars(
                select(RubricEvaluation).where(RubricEvaluation.run_id == run.id)
            )
        )
        for rubric in rows:
            rubric.status = "VERIFIED"
            rubric.score = 1.0
            rubric.improvement = None
        await db_session.flush()

        response = await client.post(
            f"/api/v1/assignments/{row['id']}/plans/regenerate",
            json={"verification_run_id": str(run.id), "force": True},
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "NO_VERIFICATION_GAPS"

    async def test_milestone_scope_rejects_a_verification_run(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        row, _user, criteria = await _prepared_assignment(client, db_session)
        await _plan(client, row["id"])
        assignment = await db_session.get(Assignment, UUID(row["id"]))
        run = await _completed_run_with_gaps(
            db_session,
            assignment=assignment,
            linked=criteria["linked"],
            unlinked=criteria["unlinked"],
        )
        await db_session.commit()

        response = await client.post(
            f"/api/v1/assignments/{row['id']}/plans/regenerate",
            json={"verification_run_id": str(run.id), "scope": "MILESTONES"},
        )
        assert response.status_code == 422
