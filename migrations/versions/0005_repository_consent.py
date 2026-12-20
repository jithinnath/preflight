"""Record explicit repository delegation and invalidate it on identity changes."""

import sqlalchemy as sa
from alembic import op

revision = "0005_repository_consent"
down_revision = "0004_repository_configuration"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "repository_consents",
        sa.Column("consent_id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("jira_project_id", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("repository_owner", sa.Text(), nullable=False),
        sa.Column("repository_name", sa.Text(), nullable=False),
        sa.Column("policy", sa.Text(), nullable=False),
        sa.Column("granted_by", sa.Text(), nullable=False),
        sa.Column(
            "granted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.statement_timestamp(),
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_by", sa.Text()),
        sa.Column("revocation_reason", sa.Text()),
    )
    op.create_index(
        "uq_repository_consents_active",
        "repository_consents",
        ["owner_id", "connection_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    # Keep the audit record after deletion and invalidate away-and-back changes.
    op.execute("""
        CREATE FUNCTION preflight_invalidate_repository_consent() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE repository_consents
            SET revoked_at = statement_timestamp(), revocation_reason = 'connection_changed'
            WHERE owner_id = OLD.owner_id AND connection_id = OLD.connection_id
                AND revoked_at IS NULL;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER preflight_repository_consent_deleted
        AFTER DELETE ON repository_connections FOR EACH ROW
        EXECUTE FUNCTION preflight_invalidate_repository_consent()
    """)
    op.execute("""
        CREATE TRIGGER preflight_repository_consent_changed
        AFTER UPDATE ON repository_connections FOR EACH ROW
        WHEN ((OLD.owner_id, OLD.connection_id, OLD.jira_project_id, OLD.provider,
               OLD.repository_owner, OLD.repository_name) IS DISTINCT FROM
              (NEW.owner_id, NEW.connection_id, NEW.jira_project_id, NEW.provider,
               NEW.repository_owner, NEW.repository_name))
        EXECUTE FUNCTION preflight_invalidate_repository_consent()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER preflight_repository_consent_changed ON repository_connections")
    op.execute("DROP TRIGGER preflight_repository_consent_deleted ON repository_connections")
    op.execute("DROP FUNCTION preflight_invalidate_repository_consent()")
    op.drop_table("repository_consents")
