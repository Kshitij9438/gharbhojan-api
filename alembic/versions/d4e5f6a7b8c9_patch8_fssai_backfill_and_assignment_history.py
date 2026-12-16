"""patch8_fssai_backfill_and_assignment_history

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-16 17:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4e5f6a7b8c9"
down_revision: Union[str, Sequence[str], None] = "c3d4e5f6a7b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Bug 5: Backfill fssai_valid_until for existing APPROVED kitchens from verified FSSAI docs,
    # falling back to a 90-day IST compliance review grace window so live kitchens do not vanish.
    op.execute(
        """
        UPDATE kitchens k
        SET fssai_valid_until = sub.max_valid
        FROM (
            SELECT ka.kitchen_id, MAX(vd.valid_until) AS max_valid
            FROM kitchen_applications ka
            JOIN verification_documents vd ON vd.application_id = ka.id
            WHERE vd.doc_type = 'fssai_licence'
              AND vd.verification_status = 'verified'
              AND vd.valid_until IS NOT NULL
            GROUP BY ka.kitchen_id
        ) sub
        WHERE k.id = sub.kitchen_id
          AND k.application_status = 'approved'
          AND k.fssai_valid_until IS NULL;
        """
    )
    op.execute(
        """
        UPDATE kitchens
        SET fssai_valid_until = ((now() AT TIME ZONE 'Asia/Kolkata')::date + INTERVAL '90 days')::date
        WHERE application_status = 'approved'
          AND fssai_valid_until IS NULL;
        """
    )

    # Preserve delivery assignment history on mid-run reassignment:
    # replace full unique(order_id) with partial unique index WHERE failed_at IS NULL.
    op.drop_constraint("delivery_assignments_order_id_key", "delivery_assignments", type_="unique")
    op.create_index("ix_delivery_assignments_order_id", "delivery_assignments", ["order_id"], unique=False)
    op.create_index(
        "uq_delivery_assignments_active_order",
        "delivery_assignments",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("failed_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_delivery_assignments_active_order", table_name="delivery_assignments")
    op.drop_index("ix_delivery_assignments_order_id", table_name="delivery_assignments")
    op.create_unique_constraint("delivery_assignments_order_id_key", "delivery_assignments", ["order_id"])