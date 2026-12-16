"""patch9_dispatch_lead_fulfilment_deadline_fssai_audit

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-16 22:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e5f6a7b8c9d0"
down_revision: Union[str, Sequence[str], None] = "d4e5f6a7b8c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "platform_config",
        sa.Column("subscription_dispatch_lead_minutes", sa.Integer(), server_default="60", nullable=False),
    )
    op.add_column(
        "subscription_fulfilments",
        sa.Column("payment_deadline_at", sa.DateTime(timezone=True), nullable=True),
    )

    # Bug 2: Audit-log and clear any unverified synthetic FSSAI expiry date on approved kitchens
    # lacking a verified fssai_licence document with a valid_until date.
    op.execute(
        """
        INSERT INTO audit_logs (id, actor_id, actor_role, action, target_type, target_id, reason, details)
        SELECT
            gen_random_uuid(),
            NULL,
            'system',
            'kitchen.fssai_proof_required',
            'kitchen',
            k.id::text,
            'Approved kitchen lacks a verified FSSAI licence document with valid_until; routed to admin compliance review',
            jsonb_build_object('previous_fssai_valid_until', k.fssai_valid_until)
        FROM kitchens k
        WHERE k.application_status = 'approved'
          AND NOT EXISTS (
              SELECT 1
              FROM kitchen_applications ka
              JOIN verification_documents vd ON vd.application_id = ka.id
              WHERE ka.kitchen_id = k.id
                AND vd.doc_type = 'fssai_licence'
                AND vd.verification_status = 'verified'
                AND vd.valid_until IS NOT NULL
          );
        """
    )
    op.execute(
        """
        UPDATE kitchens k
        SET fssai_valid_until = NULL
        WHERE k.application_status = 'approved'
          AND k.fssai_valid_until IS NOT NULL
          AND NOT EXISTS (
              SELECT 1
              FROM kitchen_applications ka
              JOIN verification_documents vd ON vd.application_id = ka.id
              WHERE ka.kitchen_id = k.id
                AND vd.doc_type = 'fssai_licence'
                AND vd.verification_status = 'verified'
                AND vd.valid_until IS NOT NULL
          );
        """
    )


def downgrade() -> None:
    op.drop_column("subscription_fulfilments", "payment_deadline_at")
    op.drop_column("platform_config", "subscription_dispatch_lead_minutes")