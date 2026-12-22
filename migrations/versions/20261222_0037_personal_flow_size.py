"""Owner's 5/3/1 size preset and order-specific budget snapshot."""

import sqlalchemy as sa
from alembic import op

revision = "20261222_0037"
down_revision = "20261222_0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("personal_execution_settings") as batch:
        batch.add_column(
            sa.Column("flow_size_mode", sa.String(12), nullable=False, server_default="USD_200")
        )
        batch.create_check_constraint(
            op.f("ck_personal_execution_settings_flow_size_mode"),
            "flow_size_mode IN ('USD_200','USD_500','PCT_5','PCT_10','PCT_20')",
        )
    with op.batch_alter_table("personal_orders") as batch:
        batch.add_column(sa.Column("flow_size_mode", sa.String(12), nullable=True))
        batch.add_column(sa.Column("flow_entry_equity", sa.Numeric(20, 2), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("personal_orders") as batch:
        batch.drop_column("flow_entry_equity")
        batch.drop_column("flow_size_mode")
    with op.batch_alter_table("personal_execution_settings") as batch:
        batch.drop_constraint(op.f("ck_personal_execution_settings_flow_size_mode"), type_="check")
        batch.drop_column("flow_size_mode")
