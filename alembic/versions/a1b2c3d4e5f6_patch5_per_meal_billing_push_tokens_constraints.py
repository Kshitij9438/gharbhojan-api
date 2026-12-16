"""patch5_per_meal_billing_push_tokens_constraints

Revision ID: a1b2c3d4e5f6
Revises: 8e001d383215
Create Date: 2026-12-16 03:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, Sequence[str], None] = "8e001d383215"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. User device tokens for push delivery (FR-090, FR-093)
    op.create_table(
        "user_device_tokens",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("platform", sa.String(length=20), nullable=False),
        sa.Column("token", sa.String(length=255), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_user_device_tokens_user_id", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token", name="uq_user_device_tokens_token"),
    )
    op.create_index("ix_user_device_tokens_user_id", "user_device_tokens", ["user_id"], unique=False)
    op.create_index("ix_user_device_tokens_token", "user_device_tokens", ["token"], unique=True)

    # 2. Notification transactional flag & delivery tracking (FR-092, FR-093)
    op.add_column("notifications", sa.Column("is_transactional", sa.Boolean(), server_default="true", nullable=False))
    op.add_column(
        "notifications",
        sa.Column(
            "delivery_status",
            sa.Enum("queued", "sent", "failed", "skipped", name="notificationdeliverystatus", native_enum=False, length=32),
            server_default="queued",
            nullable=False,
        ),
    )
    op.add_column("notifications", sa.Column("provider_reference", sa.String(length=120), nullable=True))
    op.add_column("notifications", sa.Column("failure_reason", sa.Text(), nullable=True))
    op.create_index("ix_notifications_delivery_status", "notifications", ["delivery_status"], unique=False)

    # 3. Subscription payment deadline & per-meal fulfilment payment tracking (FR-053)
    op.add_column("customer_subscriptions", sa.Column("payment_deadline_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "subscription_fulfilments",
        sa.Column(
            "payment_method",
            sa.Enum("upi", "cod", name="paymentmethod", native_enum=False, length=32),
            nullable=True,
        ),
    )
    op.add_column(
        "subscription_fulfilments",
        sa.Column(
            "payment_status",
            sa.Enum("unselected", "pending", "paid", "cod_selected", "failed", "expired", name="paymentstatus", native_enum=False, length=32),
            server_default="unselected",
            nullable=False,
        ),
    )

    # 4. Fulfilment payment/refund linkage + explicit XOR check constraints (Item 6)
    op.add_column("payments", sa.Column("fulfilment_id", sa.UUID(), nullable=True))
    op.create_index("ix_payments_fulfilment_id", "payments", ["fulfilment_id"], unique=False)
    op.create_foreign_key(
        "fk_payments_fulfilment_id",
        "payments",
        "subscription_fulfilments",
        ["fulfilment_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_payment_exactly_one_target",
        "payments",
        "((order_id IS NOT NULL)::int + (subscription_id IS NOT NULL)::int + (fulfilment_id IS NOT NULL)::int) = 1",
    )

    op.add_column("refunds", sa.Column("fulfilment_id", sa.UUID(), nullable=True))
    op.create_index("ix_refunds_fulfilment_id", "refunds", ["fulfilment_id"], unique=False)
    op.create_foreign_key(
        "fk_refunds_fulfilment_id",
        "refunds",
        "subscription_fulfilments",
        ["fulfilment_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_refund_exactly_one_target",
        "refunds",
        "((order_id IS NOT NULL)::int + (subscription_id IS NOT NULL)::int + (fulfilment_id IS NOT NULL)::int) = 1",
    )


def downgrade() -> None:
    op.drop_constraint("ck_refund_exactly_one_target", "refunds", type_="check")
    op.drop_constraint("fk_refunds_fulfilment_id", "refunds", type_="foreignkey")
    op.drop_index("ix_refunds_fulfilment_id", table_name="refunds")
    op.drop_column("refunds", "fulfilment_id")

    op.drop_constraint("ck_payment_exactly_one_target", "payments", type_="check")
    op.drop_constraint("fk_payments_fulfilment_id", "payments", type_="foreignkey")
    op.drop_index("ix_payments_fulfilment_id", table_name="payments")
    op.drop_column("payments", "fulfilment_id")

    op.drop_column("subscription_fulfilments", "payment_status")
    op.drop_column("subscription_fulfilments", "payment_method")
    op.drop_column("customer_subscriptions", "payment_deadline_at")

    op.drop_index("ix_notifications_delivery_status", table_name="notifications")
    op.drop_column("notifications", "failure_reason")
    op.drop_column("notifications", "provider_reference")
    op.drop_column("notifications", "delivery_status")
    op.drop_column("notifications", "is_transactional")

    op.drop_index("ix_user_device_tokens_token", table_name="user_device_tokens")
    op.drop_index("ix_user_device_tokens_user_id", table_name="user_device_tokens")
    op.drop_table("user_device_tokens")