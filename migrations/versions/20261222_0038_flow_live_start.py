"""Keep a per-environment owner activation boundary for foreground signals."""

import sqlalchemy as sa
from alembic import op

revision = "20261222_0038"
down_revision = "20261222_0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "personal_execution_settings",
        sa.Column("flow_live_started_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("personal_execution_settings") as batch:
        batch.drop_column("flow_live_started_at")
