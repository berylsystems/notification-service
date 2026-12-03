"""pickup_request: takeaway "order ready" requests from inbound WhatsApp messages

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03

A guest scans the QR on a takeaway bill and sends a prefilled message containing the order ref
(``<store code>-<device bill no>``, e.g. ``SGTVL-01-000013``). That opens the 24-hour customer
service window. When the kitchen marks the ticket READY, order-service puts a ``READY`` message on
``sg-notify-send`` and the sender texts the guest, but only if they wrote within 24 hours.

Like ``inbound_event`` this is a **platform-level, non-RLS** table: the inbound message carries
only the phone and the text, so the tenant is unknown when the row is created. ``tenant_id`` is
filled when the READY is delivered. The ref is also kept split into ``store_code`` (``SGTVL``) and
``order_ref`` (the device bill number, ``01-000013``) against the guest's phone. No message text is
stored. The app role's grant lives in
``handlers/migrate_handler.py`` (``_INDEX_TABLES``).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE pickup_request (
            id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            ref          varchar(40) NOT NULL CHECK (ref = upper(ref)),
            store_code   varchar(20) NOT NULL,
            order_ref    varchar(19) NOT NULL,
            phone_e164   varchar(20) NOT NULL CHECK (phone_e164 ~ '^\\+[1-9][0-9]{7,14}$'),
            received_at  timestamptz NOT NULL,
            confirmed_at timestamptz,
            notified_at  timestamptz,
            tenant_id    uuid,
            CONSTRAINT uq_pickup_request_ref_phone UNIQUE (ref, phone_e164),
            CONSTRAINT ck_pickup_request_ref_parts CHECK (ref = store_code || '-' || order_ref)
        );
        CREATE INDEX ix_pickup_request_ref_received ON pickup_request (ref, received_at);
        CREATE INDEX ix_pickup_request_store_order ON pickup_request (store_code, order_ref);
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS pickup_request CASCADE;")
