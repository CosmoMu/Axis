"""Separate intraday flow orders from legacy publication and risk orders."""

from alembic import op

revision = "20261222_0036"
down_revision = "20261212_0035"
branch_labels = None
depends_on = None

_LEGACY = "'ENTRY','TP50','TP100','STOP_EXIT','TRAILING_EXIT','SWING_CLOSE_EXIT'"
_FLOW = "'FLOW_ENTRY','FLOW_ADD','FLOW_TP1','FLOW_TP2','FLOW_EXIT'"


def _replace(allowed: str) -> None:
    name = op.f("ck_personal_orders_personal_order_purpose")
    with op.batch_alter_table("personal_orders") as batch:
        batch.drop_constraint(name, type_="check")
        batch.create_check_constraint(name, f"purpose IN ({allowed})")


def upgrade() -> None:
    _replace(f"{_LEGACY},{_FLOW}")


def downgrade() -> None:
    # Never discard existing order history. Rows using the new purposes block downgrade.
    _replace(_LEGACY)
