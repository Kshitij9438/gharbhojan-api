"""patch11_pause_expiry_legacy_ledger_and_fssai_sync

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-18 00:30:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7b8c9d0e1f2"
down_revision: Union[str, Sequence[str], None] = "f6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Bug 4: Configurable max pause duration and pause timestamp on subscriptions
    op.add_column(
        "platform_config",
        sa.Column("max_subscription_pause_days", sa.Integer(), server_default="30", nullable=False),
    )
    op.add_column(
        "customer_subscriptions",
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        """
        UPDATE customer_subscriptions
        SET paused_at = updated_at
        WHERE status = 'paused' AND paused_at IS NULL;
        """
    )

    # 2. Bug 3: Reverse unearned portions of legacy pre-Patch-10 upfront FULL_PLAN ledger credits
    #    (entry_type='customer_meal_subscription', order_id IS NULL, idempotency_key IS NULL)
    #    so subsequent deliveries earn 1/N cleanly and cancellations never leave unearned balances.
    op.execute(
        """
        WITH legacy_calc AS (
            SELECT
                le.id AS ledger_id,
                le.kitchen_id,
                le.subscription_id,
                le.gross_amount,
                le.commission_amount,
                le.net_amount,
                LEAST(
                    1.0::numeric,
                    GREATEST(
                        0.0::numeric,
                        (
                            (COUNT(sf.id) - COUNT(sf.id) FILTER (WHERE sf.status = 'delivered'))::numeric
                            / NULLIF(COUNT(sf.id), 0)::numeric
                        )
                        - COALESCE(
                            (
                                SELECT ABS(SUM(adj.net_amount))
                                FROM kitchen_ledger_entries adj
                                WHERE adj.subscription_id = le.subscription_id
                                  AND adj.order_id IS NULL
                                  AND adj.entry_type = 'adjustment'
                                  AND adj.net_amount < 0
                            ),
                            0
                        ) / NULLIF(le.net_amount, 0)
                    )
                ) AS effective_ratio
            FROM kitchen_ledger_entries le
            JOIN subscription_fulfilments sf ON sf.subscription_id = le.subscription_id
            WHERE le.entry_type = 'customer_meal_subscription'
              AND le.order_id IS NULL
              AND le.idempotency_key IS NULL
              AND le.subscription_id IS NOT NULL
              AND le.net_amount > 0
            GROUP BY le.id, le.kitchen_id, le.subscription_id, le.gross_amount, le.commission_amount, le.net_amount
        ),
        rounded AS (
            SELECT
                ledger_id,
                kitchen_id,
                subscription_id,
                ROUND(gross_amount * effective_ratio, 2) AS rev_gross,
                ROUND(commission_amount * effective_ratio, 2) AS rev_comm
            FROM legacy_calc
            WHERE effective_ratio > 0
        )
        INSERT INTO kitchen_ledger_entries (
            id,
            kitchen_id,
            order_id,
            subscription_id,
            payout_id,
            entry_type,
            description,
            gross_amount,
            commission_amount,
            adjustment_amount,
            net_amount,
            payout_status,
            idempotency_key
        )
        SELECT
            gen_random_uuid(),
            kitchen_id,
            NULL,
            subscription_id,
            NULL,
            'customer_meal_subscription',
            'Patch 11 migration: reverse unearned legacy upfront subscription credit to earned-on-delivery accounting',
            -rev_gross,
            -rev_comm,
            0.00,
            -(rev_gross - rev_comm),
            'pending',
            'legacy_sub_unearned_reversal:' || ledger_id::text
        FROM rounded
        WHERE (rev_gross - rev_comm) > 0
        ON CONFLICT (idempotency_key) DO NOTHING;
        """
    )

    # 3. Smaller issue (Patch 9 drift): Sync approved kitchens whose fssai_valid_until disagrees
    #    with their verified FSSAI licence doc (skipping kitchens renewed via audited admin FSSAI update).
    op.execute(
        """
        INSERT INTO audit_logs (id, actor_id, actor_role, action, target_type, target_id, reason, details)
        SELECT
            gen_random_uuid(),
            NULL,
            'system',
            'kitchen.fssai_synced_from_verified_doc',
            'kitchen',
            k.id::text,
            'Patch 11 migration: synced fssai_valid_until to authoritative verified FSSAI licence document date',
            jsonb_build_object(
                'previous_fssai_valid_until', k.fssai_valid_until,
                'verified_fssai_valid_until', sub.max_valid
            )
        FROM kitchens k
        JOIN (
            SELECT ka.kitchen_id, MAX(vd.valid_until) AS max_valid
            FROM kitchen_applications ka
            JOIN verification_documents vd ON vd.application_id = ka.id
            WHERE vd.doc_type = 'fssai_licence'
              AND vd.verification_status = 'verified'
              AND vd.valid_until IS NOT NULL
            GROUP BY ka.kitchen_id
        ) sub ON sub.kitchen_id = k.id
        WHERE k.application_status = 'approved'
          AND k.fssai_valid_until IS DISTINCT FROM sub.max_valid
          AND NOT EXISTS (
              SELECT 1
              FROM audit_logs al
              WHERE al.target_type = 'kitchen'
                AND al.target_id = k.id::text
                AND al.action = 'kitchen.fssai_updated'
          );
        """
    )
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
          AND k.fssai_valid_until IS DISTINCT FROM sub.max_valid
          AND NOT EXISTS (
              SELECT 1
              FROM audit_logs al
              WHERE al.target_type = 'kitchen'
                AND al.target_id = k.id::text
                AND al.action = 'kitchen.fssai_updated'
          );
        """
    )


def downgrade() -> None:
    op.drop_column("customer_subscriptions", "paused_at")
    op.drop_column("platform_config", "max_subscription_pause_days")