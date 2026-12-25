"""Live apps (contracts 1.9.0): a task's live app and the token of its link.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("live", postgresql.JSONB(), nullable=True))
    op.add_column("tasks", sa.Column("live_token", sa.Text(), nullable=True))
    op.create_unique_constraint("uq_tasks_live_token", "tasks", ["live_token"])


def downgrade() -> None:
    op.drop_constraint("uq_tasks_live_token", "tasks", type_="unique")
    op.drop_column("tasks", "live_token")
    op.drop_column("tasks", "live")
