"""Record which verification run a plan version responded to.

The learning loop turns a completed verification run's gaps into new plan work.
Without a persisted source pointer, "why does this version exist?" would only be
answerable from free-text ``reason``, which is not traceability. The foreign key
is ``ON DELETE SET NULL``: clearing verification history must never delete the
student's plan.

Revision ID: 0021_plan_verification_source
Revises: 0020_ml_intelligence
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021_plan_verification_source"
down_revision: str | None = "0020_ml_intelligence"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("academic_work_plans") as batch_op:
        batch_op.add_column(sa.Column("source_verification_run_id", sa.Uuid(), nullable=True))
        batch_op.create_foreign_key(
            # Short enough for PostgreSQL's 63-character identifier limit; the
            # model declares the same name explicitly.
            "fk_academic_work_plans_source_verification_run",
            "verification_runs",
            ["source_verification_run_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index(
            "ix_academic_work_plans_source_verification_run_id",
            ["source_verification_run_id"],
        )


def downgrade() -> None:
    with op.batch_alter_table("academic_work_plans") as batch_op:
        batch_op.drop_index("ix_academic_work_plans_source_verification_run_id")
        batch_op.drop_constraint(
            "fk_academic_work_plans_source_verification_run",
            type_="foreignkey",
        )
        batch_op.drop_column("source_verification_run_id")
