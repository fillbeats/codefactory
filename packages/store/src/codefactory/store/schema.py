"""The Postgres schema as SQLAlchemy Core tables (brief 02 §3, WS-S 1).

The migrations in ``migrations/versions`` create exactly these tables; a docker test compares the two. Change both
together: add a new migration, never edit an applied one.
"""

from __future__ import annotations

from typing import Any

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
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Dialect

from codefactory.core import storable_json, storable_text


class CleanText(TypeDecorator[str]):
    """``TEXT`` that takes any Python text, written or looked for: what Postgres cannot hold is replaced."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return storable_text(value) if isinstance(value, str) else value


class CleanJSON(TypeDecorator[Any]):
    """``JSONB`` that takes any JSON-like value: what Postgres cannot hold is replaced."""

    impl = JSONB
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return storable_json(value)

    def coerce_compared_value(self, op: Any, value: Any) -> Any:  # as SQLAlchemy asks of a JSON type's decorator
        return self.impl_instance.coerce_compared_value(op, value)


metadata = MetaData()

tasks = Table(
    "tasks",
    metadata,
    Column("id", CleanText, primary_key=True),
    Column("owner", CleanText, nullable=False),
    Column("title", CleanText, nullable=False),
    Column("status", CleanText, nullable=False),
    Column("repository", CleanText, nullable=True),
    Column("chat_id", CleanText, nullable=True),
    Column("call_id", CleanText, nullable=True),
    Column("spec", CleanJSON, nullable=False),
    Column("result", CleanJSON, nullable=True),
    Column("delivery", CleanJSON, nullable=True),
    Column("error", CleanJSON, nullable=True),
    Column("cancel_requested", Boolean, nullable=False),
    Column("last_event_seq", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("live", CleanJSON, nullable=True),  # 0002: LiveState
    Column("live_token", CleanText, nullable=True),  # 0002: the live link's token, for the gateway's lookup
    Column("machine_id", CleanText, nullable=True),  # 0004: the user's machine that runs it (D-44)
    UniqueConstraint("owner", "call_id", name="uq_tasks_owner_call_id"),
    UniqueConstraint("live_token", name="uq_tasks_live_token"),
    Index("ix_tasks_owner_created", "owner", "created_at"),
    Index("ix_tasks_status_updated", "status", "updated_at"),
)

task_events = Table(
    "task_events",
    metadata,
    Column("task_id", CleanText, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("kind", CleanText, nullable=False),
    Column("summary", CleanText, nullable=False),
    Column("data", CleanJSON, nullable=False),
    PrimaryKeyConstraint("task_id", "seq", name="pk_task_events"),
)

jobs = Table(
    "jobs",
    metadata,
    Column("id", CleanText, primary_key=True),
    Column("task_id", CleanText, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
    Column("owner", CleanText, nullable=False),
    Column("kind", CleanText, nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("available_at", DateTime(timezone=True), nullable=False),
    Column("worker_id", CleanText, nullable=True),
    Column("lease_until", DateTime(timezone=True), nullable=True),
    Column("machine_id", CleanText, nullable=True),  # 0004: only this machine may claim it; None: cloud workers only
    Index("ix_jobs_claim", "worker_id", "created_at"),
    Index("ix_jobs_machine", "machine_id", "created_at"),
    Index("ix_jobs_task", "task_id"),
)

workspace_secrets = Table(
    "workspace_secrets",
    metadata,
    Column("owner", CleanText, nullable=False),
    Column("repository", CleanText, nullable=False),
    Column("name", CleanText, nullable=False),
    Column("ciphertext", LargeBinary, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    PrimaryKeyConstraint("owner", "repository", "name", name="pk_workspace_secrets"),
)

user_settings = Table(  # 0003: each user's Code Factory settings (D-38), checked by codefactory.core.user_settings
    "user_settings",
    metadata,
    Column("owner", CleanText, primary_key=True),
    Column("values", CleanJSON, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

machines = Table(  # 0004: users' own computers that run their tasks (D-44)
    "machines",
    metadata,
    Column("id", CleanText, primary_key=True),
    Column("owner", CleanText, nullable=False),
    Column("name", CleanText, nullable=False),
    Column("platform", CleanText, nullable=False),
    Column("public_key", CleanText, nullable=False),
    Column("fingerprint", CleanText, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("last_seen_at", DateTime(timezone=True), nullable=True),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
    Column("mode", CleanText, nullable=True),
    Column("version", CleanText, nullable=True),
    Column("slots", Integer, nullable=True),
    UniqueConstraint("public_key", name="uq_machines_public_key"),
    Index("ix_machines_owner", "owner", "created_at"),
)
