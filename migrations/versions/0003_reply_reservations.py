"""Allow a reserved clarification reply to retry against its original prompt."""

import sqlalchemy as sa
from alembic import op

revision = "0003_reply_reservations"
down_revision = "0002_a2a_tasks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("a2a_task_replies", sa.Column("prompt_id", sa.Text(), nullable=True))
    op.add_column(
        "a2a_task_workflows",
        sa.Column("prompt_retry", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("a2a_task_workflows", "prompt_retry")
    op.drop_column("a2a_task_replies", "prompt_id")
