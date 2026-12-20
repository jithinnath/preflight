"""Keep project configuration changes ordered across disconnects."""

import sqlalchemy as sa
from alembic import op

revision = "0006_onboarding_revision"
down_revision = "0005_repository_consent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "projects",
        sa.Column("configuration_version", sa.BigInteger(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("projects", "configuration_version")
