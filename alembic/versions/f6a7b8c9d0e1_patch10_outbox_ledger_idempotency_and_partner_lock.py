"""patch10_outbox_ledger_idempotency_and_partner_lock

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-17 01:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f6a7b8c9d0e1"
down_revision: Union[str, Sequence[str], None] = "e5f6a7b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Ledger idempotency key (prevents duplicate earnings or reversals)
    op.add_column("kitchen_ledger_entries", sa.Column("idempotency_key", sa.String(length=120), nullable=True))
    op.create_index(
        "uq_kitchen_ledger_entries_idempotency_key",
        "kitchen_ledger_entries",
        ["idempotency_key"],
        unique=True,
    )

    # 2. Postgres-as-outbox retry metadata for Refunds and Notifications
    op.add_column("refunds", sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False))
    op.add_column("refunds", sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column("notifications", sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False))
    op.add_column("notifications", sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True))

    # 3. Subscription dietary flag (stops hardcoding is_veg=True)
    op.add_column("subscription_plans", sa.Column("is_veg", sa.Boolean(), server_default="true", nullable=False))
    op.add_column("customer_subscriptions", sa.Column("is_veg_snapshot", sa.Boolean(), server_default="true", nullable=False))

    # 4. Prevent concurrent double-accept from giving one delivery partner two active runs
    op.create_index(
        "uq_delivery_assignments_active_partner",
        "delivery_assignments",
        ["partner_id"],
        unique=True,
        postgresql_where=sa.text("delivered_at IS NULL AND failed_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_delivery_assignments_active_partner", table_name="delivery_assignments")
    op.drop_column("customer_subscriptions", "is_veg_snapshot")
    op.drop_column("subscription_plans", "is_veg")
    op.drop_column("notifications", "next_retry_at")
    op.drop_column("notifications", "attempt_count")
    op.drop_column("refunds", "next_retry_at")
    op.drop_column("refunds", "attempt_count")
    op.drop_index("uq_kitchen_ledger_entries_idempotency_key", table_name="kitchen_ledger_entries")
    op.drop_column("kitchen_ledger_entries", "idempotency_key")