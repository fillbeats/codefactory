"""Machines (D-44): users' own computers that run their tasks, and which jobs only a machine may claim.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-28
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "machines",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("public_key", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("mode", sa.Text(), nullable=True),
        sa.Column("version", sa.Text(), nullable=True),
        sa.Column("slots", sa.Integer(), nullable=True),
        sa.UniqueConstraint("public_key", name="uq_machines_public_key"),
    )
    op.create_index("ix_machines_owner", "machines", ["owner", "created_at"])
    op.add_column("tasks", sa.Column("machine_id", sa.Text(), nullable=True))
    op.add_column("jobs", sa.Column("machine_id", sa.Text(), nullable=True))
    op.create_index("ix_jobs_machine", "jobs", ["machine_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_jobs_machine", table_name="jobs")
    op.drop_column("jobs", "machine_id")
    op.drop_column("tasks", "machine_id")
    op.drop_index("ix_machines_owner", table_name="machines")
    op.drop_table("machines")
