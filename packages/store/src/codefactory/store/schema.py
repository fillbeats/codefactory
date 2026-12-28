"""The Postgres schema as SQLAlchemy Core tables (brief 02 §3, WS-S 1).

The migrations in ``migrations/versions`` create exactly these tables; a docker test compares the two. Change both
together: add a new migration, never edit an applied one.
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()

tasks = Table(
    "tasks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("owner", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("repository", Text, nullable=True),
    Column("chat_id", Text, nullable=True),
    Column("call_id", Text, nullable=True),
    Column("spec", JSONB, nullable=False),
    Column("result", JSONB, nullable=True),
    Column("delivery", JSONB, nullable=True),
    Column("error", JSONB, nullable=True),
    Column("cancel_requested", Boolean, nullable=False),
    Column("last_event_seq", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("live", JSONB, nullable=True),  # 0002: LiveState
    Column("live_token", Text, nullable=True),  # 0002: the live link's token, for the gateway's lookup
    Column("machine_id", Text, nullable=True),  # 0004: the user's machine that runs it (D-44)
    UniqueConstraint("owner", "call_id", name="uq_tasks_owner_call_id"),
    UniqueConstraint("live_token", name="uq_tasks_live_token"),
    Index("ix_tasks_owner_created", "owner", "created_at"),
    Index("ix_tasks_status_updated", "status", "updated_at"),
)

task_events = Table(
    "task_events",
    metadata,
    Column("task_id", Text, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("kind", Text, nullable=False),
    Column("summary", Text, nullable=False),
    Column("data", JSONB, nullable=False),
    PrimaryKeyConstraint("task_id", "seq", name="pk_task_events"),
)

jobs = Table(
    "jobs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("task_id", Text, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
    Column("owner", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("available_at", DateTime(timezone=True), nullable=False),
    Column("worker_id", Text, nullable=True),
    Column("lease_until", DateTime(timezone=True), nullable=True),
    Column("machine_id", Text, nullable=True),  # 0004: only this machine may claim it; None: cloud workers only
    Index("ix_jobs_claim", "worker_id", "created_at"),
    Index("ix_jobs_machine", "machine_id", "created_at"),
    Index("ix_jobs_task", "task_id"),
)

workspace_secrets = Table(
    "workspace_secrets",
    metadata,
    Column("owner", Text, nullable=False),
    Column("repository", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("ciphertext", LargeBinary, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    PrimaryKeyConstraint("owner", "repository", "name", name="pk_workspace_secrets"),
)

user_settings = Table(  # 0003: each user's Code Factory settings (D-38), checked by codefactory.core.user_settings
    "user_settings",
    metadata,
    Column("owner", Text, primary_key=True),
    Column("values", JSONB, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

machines = Table(  # 0004: users' own computers that run their tasks (D-44)
    "machines",
    metadata,
    Column("id", Text, primary_key=True),
    Column("owner", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("platform", Text, nullable=False),
    Column("public_key", Text, nullable=False),
    Column("fingerprint", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True), nullable=True),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
    Column("mode", Text, nullable=True),
    Column("version", Text, nullable=True),
    Column("slots", Integer, nullable=True),
    UniqueConstraint("public_key", name="uq_machines_public_key"),
    Index("ix_machines_owner", "owner", "created_at"),
)
