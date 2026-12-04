"""Signed, short-lived **flow tokens** for the in-WhatsApp ordering Flow (Phase 2).

A flow token binds one Flow session to a (tenant, outlet, phone) and an expiry. It is minted when
we send the Flow message (:mod:`..services.webhooks` order intent) and verified on every call to
the Flow data endpoint (``POST /flows/order``). It also doubles as the order's idempotency key, so
re-submitting the same Flow never places a second order.

Format (two base64url parts joined by ``.``)::

    base64url("v1.<tenant_id>.<outlet_id>.<phone_e164>.<exp_epoch>")
      + "." + base64url(HMAC_SHA256(subkey(app_secret, "flow-token"), that-payload))

The HMAC is taken over the *raw* ``v1.…`` payload bytes (not its base64url form). The signing key
is a purpose-bound sub-key of the WhatsApp app secret, derived with the same
:func:`sg_commons.device_tokens.subkey` helper the device tokens use. Signatures are compared in
constant time; neither part of the token contains a ``.`` (base64url has none; UUIDs and E.164
numbers have none), so a single ``.`` split is unambiguous.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from datetime import UTC, datetime, timedelta

from sg_commons.device_tokens import subkey

LABEL = "flow-token"
DEFAULT_TTL = timedelta(hours=24)


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + pad)


def make(
    app_secret: bytes,
    tenant_id: str,
    outlet_id: str,
    phone_e164: str,
    *,
    ttl: timedelta = DEFAULT_TTL,
    now: datetime | None = None,
) -> str:
    """Mint a flow token for ``(tenant_id, outlet_id, phone_e164)`` valid for ``ttl``."""
    now = now or datetime.now(UTC)
    exp = int((now + ttl).timestamp())
    payload = f"v1.{tenant_id}.{outlet_id}.{phone_e164}.{exp}".encode()
    signature = hmac.new(subkey(app_secret, LABEL), payload, hashlib.sha256).digest()
    return f"{_b64u(payload)}.{_b64u(signature)}"


def verify(app_secret: bytes, token: str, *, now: datetime | None = None) -> dict[str, str] | None:
    """Return ``{"tenant_id", "outlet_id", "phone"}`` for a valid token, else ``None``
    (bad format, bad signature, or expired)."""
    now = now or datetime.now(UTC)
    parts = token.split(".")
    if len(parts) != 2:
        return None
    try:
        payload = _b64u_decode(parts[0])
        signature = _b64u_decode(parts[1])
    except (binascii.Error, ValueError):
        return None
    expected = hmac.new(subkey(app_secret, LABEL), payload, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        return None
    fields = payload.decode("utf-8", "replace").split(".")
    if len(fields) != 5 or fields[0] != "v1":
        return None
    _, tenant_id, outlet_id, phone, exp_raw = fields
    try:
        exp = int(exp_raw)
    except ValueError:
        return None
    if exp <= int(now.timestamp()):
        return None
    return {"tenant_id": tenant_id, "outlet_id": outlet_id, "phone": phone}
