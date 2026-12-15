from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    Sequence,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class WorkflowRow(Base):
    __tablename__ = "workflows"
    __table_args__ = (
        CheckConstraint("version >= 0", name="ck_workflows_version"),
        CheckConstraint(
            "state IN ('ready', 'running', 'awaiting_answers', 'completed', 'failed', 'cancelled')",
            name="ck_workflows_state",
        ),
    )

    owner_id: Mapped[str] = mapped_column(Text, primary_key=True)
    workflow_id: Mapped[UUID] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)


task_versions = Sequence("a2a_task_version_seq", metadata=Base.metadata)


class TaskRow(Base):
    __tablename__ = "a2a_tasks"
    __table_args__ = (
        CheckConstraint("owner_id <> ''", name="ck_a2a_tasks_owner"),
        UniqueConstraint("owner_id", "task_id", "context_id", name="uq_a2a_tasks_identity"),
    )

    task_id: Mapped[str] = mapped_column(Text(collation="C"), primary_key=True)
    owner_id: Mapped[str] = mapped_column(Text)
    context_id: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[int] = mapped_column(Integer)
    status_ns: Mapped[Decimal | None] = mapped_column(Numeric(21, 0))
    payload: Mapped[bytes] = mapped_column(LargeBinary)


Index(
    "ix_a2a_tasks_owner_page",
    TaskRow.owner_id,
    TaskRow.status_ns.desc().nulls_last(),
    TaskRow.task_id.desc(),
)


class TaskWorkflowRow(Base):
    __tablename__ = "a2a_task_workflows"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_id", "task_id", "context_id"],
            ["a2a_tasks.owner_id", "a2a_tasks.task_id", "a2a_tasks.context_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["owner_id", "workflow_id"], ["workflows.owner_id", "workflows.workflow_id"]
        ),
        UniqueConstraint("owner_id", "workflow_id", name="uq_a2a_task_workflows_workflow"),
    )

    owner_id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(Text, primary_key=True)
    context_id: Mapped[str] = mapped_column(Text)
    workflow_id: Mapped[UUID]
    prompt_id: Mapped[str] = mapped_column(Text)
    prompt_version: Mapped[int] = mapped_column(BigInteger)
    prompt_retry: Mapped[bool] = mapped_column(Boolean, server_default=false())


class TaskReplyRow(Base):
    __tablename__ = "a2a_task_replies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_id", "task_id"],
            ["a2a_task_workflows.owner_id", "a2a_task_workflows.task_id"],
            ondelete="CASCADE",
        ),
    )

    owner_id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[str] = mapped_column(Text, primary_key=True)
    reply_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # NULL denotes a consumed reply or a legacy replay-protection entry.
    prompt_id: Mapped[str | None] = mapped_column(Text)
