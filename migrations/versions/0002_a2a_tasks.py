"""Persist A2A tasks, workflow associations and clarification reply IDs."""

import sqlalchemy as sa
from alembic import op

revision = "0002_a2a_tasks"
down_revision = "0001_workflows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.schema.CreateSequence(sa.Sequence("a2a_task_version_seq")))
    op.create_table(
        "a2a_tasks",
        sa.Column("task_id", sa.Text(collation="C"), primary_key=True),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("context_id", sa.Text(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.Integer(), nullable=False),
        sa.Column("status_ns", sa.Numeric(21, 0)),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("owner_id <> ''", name="ck_a2a_tasks_owner"),
        sa.UniqueConstraint("owner_id", "task_id", "context_id", name="uq_a2a_tasks_identity"),
    )
    op.create_index(
        "ix_a2a_tasks_owner_page",
        "a2a_tasks",
        ["owner_id", sa.text("status_ns DESC NULLS LAST"), sa.text("task_id DESC")],
    )
    op.create_table(
        "a2a_task_workflows",
        sa.Column("owner_id", sa.Text(), primary_key=True),
        sa.Column("task_id", sa.Text(), primary_key=True),
        sa.Column("context_id", sa.Text(), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("prompt_id", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["owner_id", "task_id", "context_id"],
            ["a2a_tasks.owner_id", "a2a_tasks.task_id", "a2a_tasks.context_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "workflow_id"], ["workflows.owner_id", "workflows.workflow_id"]
        ),
        sa.UniqueConstraint("owner_id", "workflow_id", name="uq_a2a_task_workflows_workflow"),
    )
    op.create_table(
        "a2a_task_replies",
        sa.Column("owner_id", sa.Text(), primary_key=True),
        sa.Column("task_id", sa.Text(), primary_key=True),
        sa.Column("reply_id", sa.Text(), primary_key=True),
        sa.ForeignKeyConstraint(
            ["owner_id", "task_id"],
            ["a2a_task_workflows.owner_id", "a2a_task_workflows.task_id"],
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    op.drop_table("a2a_task_replies")
    op.drop_table("a2a_task_workflows")
    op.drop_table("a2a_tasks")
    op.execute(sa.schema.DropSequence(sa.Sequence("a2a_task_version_seq")))
