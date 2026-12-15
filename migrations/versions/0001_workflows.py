"""Create the workflows table."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001_workflows"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workflows",
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.statement_timestamp(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.statement_timestamp(),
            nullable=False,
        ),
        sa.Column("content", JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("owner_id", "workflow_id"),
        sa.CheckConstraint("version >= 0", name="ck_workflows_version"),
        sa.CheckConstraint(
            "state IN ('ready', 'running', 'awaiting_answers', 'completed', 'failed', 'cancelled')",
            name="ck_workflows_state",
        ),
    )


def downgrade() -> None:
    op.drop_table("workflows")
