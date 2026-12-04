"""order_status_notice: dedupe the "order accepted/rejected" WhatsApp per ticket+state

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03

When staff accept / reject / block a WhatsApp (online) order, order-service enqueues an
``ORDER_STATUS`` message. SQS is at-least-once, so we record (ticket_id, state) here and skip a
redelivery, so the customer is texted once per transition. Platform-level, non-RLS, like
``inbound_event`` / ``pickup_request`` (no tenant context for the app role to filter on).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE order_status_notice (
            ticket_id  uuid NOT NULL,
            state      varchar(10) NOT NULL,
            notified_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (ticket_id, state)
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS order_status_notice CASCADE;")
