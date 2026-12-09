"""Queue bookkeeping, archive provenance and OCR warnings.

Ingestion moved from a request-bound call to a claimable job so a large deck
can outlive one HTTP request. The queue is the job table itself: a worker
claims a row with ``FOR UPDATE SKIP LOCKED`` (or a plain claim on SQLite),
holds a lease, and a crashed worker's lease expires. No second system has to
agree with the database about what is running.

Archive members and OCR add provenance that the schema must be able to cite:
the member path lives on the section, and a successful run may carry a
non-fatal warning (OCR text can be wrong; a member was skipped).

Revision ID: 0023_ingestion_queue
Revises: 0022_academic_memory
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023_ingestion_queue"
down_revision: str | None = "0022_academic_memory"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "document_sections",
        sa.Column("source_path", sa.String(length=500), nullable=True),
    )
    # SQLite cannot ALTER constraints, so the SQLite suite needs batch mode.
    with op.batch_alter_table("document_ingestion_jobs") as batch:
        batch.add_column(sa.Column("warning", sa.String(length=500), nullable=True))
        batch.add_column(sa.Column("requested_by_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_foreign_key(
            "fk_document_ingestion_jobs_requested_by_id_users",
            "users",
            ["requested_by_id"],
            ["id"],
            ondelete="SET NULL",
        )
    op.create_index(
        "ix_document_ingestion_jobs_queue",
        "document_ingestion_jobs",
        ["status", "next_attempt_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_document_ingestion_jobs_queue", table_name="document_ingestion_jobs"
    )
    with op.batch_alter_table("document_ingestion_jobs") as batch:
        batch.drop_constraint(
            "fk_document_ingestion_jobs_requested_by_id_users", type_="foreignkey"
        )
        batch.drop_column("lease_expires_at")
        batch.drop_column("next_attempt_at")
        batch.drop_column("requested_by_id")
        batch.drop_column("warning")
    op.drop_column("document_sections", "source_path")
