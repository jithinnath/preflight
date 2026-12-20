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
    text,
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


class InstallationRow(Base):
    __tablename__ = "installations"
    __table_args__ = (
        CheckConstraint("owner_id ~ '[^[:space:]]'", name="ck_installations_owner"),
        CheckConstraint("status IN ('active', 'suspended')", name="ck_installations_status"),
    )

    owner_id: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )


class ProjectRow(Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint("jira_project_id ~ '[^[:space:]]'", name="ck_projects_jira_project"),
        ForeignKeyConstraint(
            ["owner_id"], ["installations.owner_id"], name="fk_projects_installation"
        ),
    )

    owner_id: Mapped[str] = mapped_column(Text, primary_key=True)
    jira_project_id: Mapped[str] = mapped_column(Text, primary_key=True)
    configuration_version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )


class CredentialRow(Base):
    __tablename__ = "credentials"
    __table_args__ = (
        CheckConstraint("provider = 'github'", name="ck_credentials_provider"),
        CheckConstraint("auth_type = 'fine_grained_pat'", name="ck_credentials_auth_type"),
        CheckConstraint("octet_length(encrypted_secret) > 0", name="ck_credentials_secret"),
        CheckConstraint("octet_length(nonce) > 0", name="ck_credentials_nonce"),
        CheckConstraint("key_version > 0", name="ck_credentials_key_version"),
        ForeignKeyConstraint(
            ["owner_id"], ["installations.owner_id"], name="fk_credentials_installation"
        ),
        UniqueConstraint(
            "owner_id", "credential_id", "provider", name="uq_credentials_identity_provider"
        ),
    )

    owner_id: Mapped[str] = mapped_column(Text, primary_key=True)
    credential_id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(Text)
    auth_type: Mapped[str] = mapped_column(Text)
    encrypted_secret: Mapped[bytes] = mapped_column(
        LargeBinary, deferred=True, deferred_raiseload=True
    )
    nonce: Mapped[bytes] = mapped_column(LargeBinary, deferred=True, deferred_raiseload=True)
    key_version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )


class RepositoryConnectionRow(Base):
    __tablename__ = "repository_connections"
    __table_args__ = (
        CheckConstraint("provider = 'github'", name="ck_repository_connections_provider"),
        CheckConstraint(
            "repository_owner ~ '[^[:space:]]'", name="ck_repository_connections_repo_owner"
        ),
        CheckConstraint(
            "repository_name ~ '[^[:space:]]'", name="ck_repository_connections_repo_name"
        ),
        ForeignKeyConstraint(
            ["owner_id", "jira_project_id"],
            ["projects.owner_id", "projects.jira_project_id"],
            name="fk_repository_connections_project",
        ),
        ForeignKeyConstraint(
            ["owner_id", "credential_id", "provider"],
            ["credentials.owner_id", "credentials.credential_id", "credentials.provider"],
            name="fk_repository_connections_credential",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("owner_id", "jira_project_id", name="uq_repository_connections_project"),
        Index("ix_repository_connections_credential", "owner_id", "credential_id", "provider"),
    )

    owner_id: Mapped[str] = mapped_column(Text, primary_key=True)
    connection_id: Mapped[UUID] = mapped_column(primary_key=True)
    jira_project_id: Mapped[str] = mapped_column(Text)
    credential_id: Mapped[UUID]
    provider: Mapped[str] = mapped_column(Text)
    repository_owner: Mapped[str] = mapped_column(Text)
    repository_name: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )


class RepositoryConsentRow(Base):
    __tablename__ = "repository_consents"
    __table_args__ = (
        Index(
            "uq_repository_consents_active",
            "owner_id",
            "connection_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    consent_id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[str] = mapped_column(Text)
    connection_id: Mapped[UUID]
    jira_project_id: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    repository_owner: Mapped[str] = mapped_column(Text)
    repository_name: Mapped[str] = mapped_column(Text)
    policy: Mapped[str] = mapped_column(Text)
    granted_by: Mapped[str] = mapped_column(Text)
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.statement_timestamp()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[str | None] = mapped_column(Text)
    revocation_reason: Mapped[str | None] = mapped_column(Text)
