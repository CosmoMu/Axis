"""Private intraday simulation and delivery checkpoints."""

import sqlalchemy as sa
from alembic import op

revision = "20261212_0035"
down_revision = "20261007_0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "flow_sessions",
        sa.Column(
            "guild_id", sa.BigInteger(), sa.ForeignKey("guild_config.guild_id"), primary_key=True
        ),
        sa.Column("session_date", sa.Date(), primary_key=True),
        sa.Column("payload", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("flow_sessions")
