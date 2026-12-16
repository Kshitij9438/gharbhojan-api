"""patch7_sub_delivery_and_config_seed

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-16 17:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c3d4e5f6a7b8"
down_revision: Union[str, Sequence[str], None] = "b2c3d4e5f6a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "platform_config",
        sa.Column("subscription_auto_confirm", sa.Boolean(), server_default="true", nullable=False),
    )
    op.add_column(
        "platform_config",
        sa.Column("max_delivery_offer_attempts", sa.Integer(), server_default="3", nullable=False),
    )

    # Bug 1: Guarantee default platform_config row exists on any fresh migrated database
    op.execute(
        """
        INSERT INTO platform_config (
            id, key, commission_rate, kitchen_accept_seconds, upi_payment_seconds,
            max_cod_amount, cod_require_prepaid_first_order, cod_max_failed_before_suspend
        )
        VALUES (gen_random_uuid(), 'default', 0.1200, 120, 300, 500.00, true, 2)
        ON CONFLICT (key) DO NOTHING;
        """
    )

    # Bug 2: Link subscription fulfilments to real delivery Orders
    op.add_column("subscription_fulfilments", sa.Column("order_id", sa.UUID(), nullable=True))
    op.create_index("ix_subscription_fulfilments_order_id", "subscription_fulfilments", ["order_id"], unique=True)
    op.create_foreign_key(
        "fk_subscription_fulfilments_order_id",
        "subscription_fulfilments",
        "orders",
        ["order_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_subscription_fulfilments_order_id", "subscription_fulfilments", type_="foreignkey")
    op.drop_index("ix_subscription_fulfilments_order_id", table_name="subscription_fulfilments")
    op.drop_column("subscription_fulfilments", "order_id")

    op.drop_column("platform_config", "max_delivery_offer_attempts")
    op.drop_column("platform_config", "subscription_auto_confirm")