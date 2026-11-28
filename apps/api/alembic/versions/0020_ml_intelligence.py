"""ML intelligence layer: datasets, registry, predictions, outcomes.

Four tables keep the loop honest:

* ``ml_datasets`` — immutable training snapshots with the label spec and split.
* ``ml_models`` — versioned artifacts and their offline evaluation record.
  ``gate_passed`` is what the offline gate decided; only ``PRODUCTION`` serves.
* ``ml_predictions`` — the feature snapshot as computed at inference time.
* ``ml_outcomes`` — the measured result for one prediction.

``ml_predictions.run_id`` is intentionally not a foreign key: a run may be
deleted while its recorded predictions remain useful for training. The
workspace is the retention boundary and does cascade.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020_ml_intelligence"
down_revision: str | None = "0019_migrated_timestamp_defaults"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ml_datasets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("task", sa.String(length=40), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("feature_version", sa.String(length=60), nullable=False),
        sa.Column("rows", sa.Integer(), nullable=False),
        sa.Column("groups", sa.Integer(), nullable=False),
        sa.Column("label_spec", sa.JSON(), nullable=False),
        sa.Column("split", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(length=120), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "workspace_id", "task", "version", name="uq_ml_datasets_workspace_task_version"
        ),
        sa.CheckConstraint("task IN ('TASK_DURATION', 'TASK_FAILURE')", name="task_valid"),
    )

    op.create_table(
        "ml_models",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("task", sa.String(length=40), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("artifact_kind", sa.String(length=30), nullable=False),
        sa.Column("artifact_path", sa.String(length=500), nullable=False),
        sa.Column("feature_version", sa.String(length=60), nullable=False),
        sa.Column("metrics", sa.JSON(), nullable=False),
        sa.Column("baselines", sa.JSON(), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), nullable=True),
        sa.Column("gate_passed", sa.Boolean(), nullable=False),
        sa.Column("trained_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("promoted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["dataset_id"], ["ml_datasets.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "workspace_id", "task", "version", name="uq_ml_models_workspace_task_version"
        ),
        sa.CheckConstraint("task IN ('TASK_DURATION', 'TASK_FAILURE')", name="task_valid"),
        sa.CheckConstraint(
            "status IN ('EXPERIMENTAL', 'VALIDATED', 'STAGING', 'PRODUCTION', "
            "'DEPRECATED', 'ARCHIVED')",
            name="status_valid",
        ),
    )
    op.create_index(
        "ix_ml_models_workspace_task_status",
        "ml_models",
        ["workspace_id", "task", "status"],
        unique=False,
    )

    op.create_table(
        "ml_predictions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("task", sa.String(length=40), nullable=False),
        sa.Column("subject_kind", sa.String(length=20), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("model_id", sa.Uuid(), nullable=True),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column("model_version", sa.String(length=60), nullable=False),
        sa.Column("feature_version", sa.String(length=60), nullable=False),
        sa.Column("features", sa.JSON(), nullable=False),
        sa.Column("prediction", sa.JSON(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["model_id"], ["ml_models.id"], ondelete="SET NULL"
        ),
        sa.CheckConstraint("task IN ('TASK_DURATION', 'TASK_FAILURE')", name="task_valid"),
        sa.CheckConstraint("subject_kind IN ('PLAN_TASK')", name="subject_kind_valid"),
        sa.CheckConstraint("source IN ('MODEL', 'BASELINE')", name="source_valid"),
    )
    op.create_index(
        "ix_ml_predictions_task_created", "ml_predictions", ["task", "created_at"], unique=False
    )
    op.create_index(
        "ix_ml_predictions_workspace_created",
        "ml_predictions",
        ["workspace_id", "created_at"],
        unique=False,
    )
    op.create_index("ix_ml_predictions_run_id", "ml_predictions", ["run_id"], unique=False)
    op.create_index(
        "ix_ml_predictions_subject", "ml_predictions", ["subject_kind", "subject_id"], unique=False
    )

    op.create_table(
        "ml_outcomes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("prediction_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("actual", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(length=40), nullable=False),
        sa.Column(
            "observed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["prediction_id"],
            ["ml_predictions.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("prediction_id", name="uq_ml_outcomes_prediction"),
        sa.CheckConstraint("status IN ('RESOLVED', 'VOID')", name="status_valid"),
    )
    op.create_index("ix_ml_outcomes_status", "ml_outcomes", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_ml_outcomes_status", table_name="ml_outcomes")
    op.drop_table("ml_outcomes")
    op.drop_index("ix_ml_predictions_subject", table_name="ml_predictions")
    op.drop_index("ix_ml_predictions_run_id", table_name="ml_predictions")
    op.drop_index("ix_ml_predictions_workspace_created", table_name="ml_predictions")
    op.drop_index("ix_ml_predictions_task_created", table_name="ml_predictions")
    op.drop_table("ml_predictions")
    op.drop_index("ix_ml_models_workspace_task_status", table_name="ml_models")
    op.drop_table("ml_models")
    op.drop_table("ml_datasets")
