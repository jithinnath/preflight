"""Persist installation-scoped repository configuration."""

import sqlalchemy as sa
from alembic import op

revision = "0004_repository_configuration"
down_revision = "0003_reply_reservations"
branch_labels = None
depends_on = None


def _timestamps() -> tuple[sa.Column, sa.Column]:
    return (
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
    )


def upgrade() -> None:
    op.create_table(
        "installations",
        sa.Column("owner_id", sa.Text(), primary_key=True),
        sa.Column("status", sa.Text(), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("owner_id ~ '[^[:space:]]'", name="ck_installations_owner"),
        sa.CheckConstraint("status IN ('active', 'suspended')", name="ck_installations_status"),
    )
    op.create_table(
        "projects",
        sa.Column("owner_id", sa.Text(), primary_key=True),
        sa.Column("jira_project_id", sa.Text(), primary_key=True),
        *_timestamps(),
        sa.CheckConstraint("jira_project_id ~ '[^[:space:]]'", name="ck_projects_jira_project"),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["installations.owner_id"], name="fk_projects_installation"
        ),
    )
    op.create_table(
        "credentials",
        sa.Column("owner_id", sa.Text(), primary_key=True),
        sa.Column("credential_id", sa.Uuid(), primary_key=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("auth_type", sa.Text(), nullable=False),
        sa.Column("encrypted_secret", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("key_version", sa.Integer(), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("provider = 'github'", name="ck_credentials_provider"),
        sa.CheckConstraint("auth_type = 'fine_grained_pat'", name="ck_credentials_auth_type"),
        sa.CheckConstraint("octet_length(encrypted_secret) > 0", name="ck_credentials_secret"),
        sa.CheckConstraint("octet_length(nonce) > 0", name="ck_credentials_nonce"),
        sa.CheckConstraint("key_version > 0", name="ck_credentials_key_version"),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["installations.owner_id"], name="fk_credentials_installation"
        ),
        sa.UniqueConstraint(
            "owner_id", "credential_id", "provider", name="uq_credentials_identity_provider"
        ),
    )
    op.create_table(
        "repository_connections",
        sa.Column("owner_id", sa.Text(), primary_key=True),
        sa.Column("connection_id", sa.Uuid(), primary_key=True),
        sa.Column("jira_project_id", sa.Text(), nullable=False),
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("repository_owner", sa.Text(), nullable=False),
        sa.Column("repository_name", sa.Text(), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("provider = 'github'", name="ck_repository_connections_provider"),
        sa.CheckConstraint(
            "repository_owner ~ '[^[:space:]]'", name="ck_repository_connections_repo_owner"
        ),
        sa.CheckConstraint(
            "repository_name ~ '[^[:space:]]'", name="ck_repository_connections_repo_name"
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "jira_project_id"],
            ["projects.owner_id", "projects.jira_project_id"],
            name="fk_repository_connections_project",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "credential_id", "provider"],
            ["credentials.owner_id", "credentials.credential_id", "credentials.provider"],
            name="fk_repository_connections_credential",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "owner_id", "jira_project_id", name="uq_repository_connections_project"
        ),
    )
    op.create_index(
        "ix_repository_connections_credential",
        "repository_connections",
        ["owner_id", "credential_id", "provider"],
    )


def downgrade() -> None:
    op.drop_table("repository_connections")
    op.drop_table("credentials")
    op.drop_table("projects")
    op.drop_table("installations")
