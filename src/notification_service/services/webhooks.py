"""Provider webhook processing (the HTTP route verifies the signature first).

* **Status updates** carry only the provider message id: ``message_ref`` (non-RLS, ids only)
  maps it to the tenant, then the row is updated in a tenant-scoped session, forward-only
  (QUEUED < SENT < DELIVERED < READ; FAILED only from QUEUED/SENT), so out-of-order webhooks never
  regress READ to DELIVERED. A READ also fills a missing ``delivered_at``.
* **Inbound messages** are de-duplicated by provider id (``inbound_event``; providers retry
  webhooks). A STOP-type reply (``STOP``, ``STOP ALL``, ``UNSUBSCRIBE``, ``stop promotions``,
  case-insensitive) appends an OPTED_OUT consent (source STOP_REPLY) in **every** tenant where the
  phone is a customer -- the number is shared, so the guest can't tell restaurants apart -- and
  sends one confirmation text (free inside the 24-hour window). START is ignored: opting in
  happens only at the POS or by an admin.
* **Pickup requests.** Any other text containing a takeaway order ref (``SGTVL-01-000013``, see
  ``PICKUP_REF_RE``; the QR on a takeaway bill prefills it) upserts ``pickup_request(ref, phone)``
  with the message time. The first request for a (ref, phone) gets one confirmation text; a repeat
  request re-arms an already-notified row (``notified_at`` back to NULL) without a second
  confirmation. STOP always wins over a ref. The message text is never stored. Anything with
  neither STOP nor a ref is ignored.
"""

from __future__ import annotations

import base64
import re
from typing import Any

from aws_lambda_powertools import Logger
from sg_commons.db import admin_session, tenant_session
from sqlalchemy import Engine, text

from ..domain.enums import (
    PICKUP_REF_RE,
    STOP_WORDS,
    ConsentSource,
    ConsentStatus,
    MessageStatus,
    mask_phone,
    status_advances,
)
from ..providers.base import InboundMessage, ProviderError, StatusUpdate, WhatsAppProvider
from . import customers, flow_token
from .online_client import OnlineClient, OnlineClientError

logger = Logger(service="notification-service", child=True)

STOP_CONFIRMATION = (
    "You have been unsubscribed from promotional WhatsApp messages from restaurants using this "
    "number. You will still receive bills and sign-in codes you ask for."
)
PICKUP_CONFIRMATION = "Thanks! We'll message you here when order {ref} is ready."
ORDER_NOT_READY = (
    "Online ordering isn't switched on yet. Please order at the counter — we'll be ready for you."
)
ORDER_NO_STORE = (
    "Sorry, we couldn't start your order just now. Please try again shortly, or order at the "
    "counter."
)
ORDER_LINK_TEXT = (
    "For ordering{store}, tap here 👇\n{url}\n\n"
    "Choose your items and place your order, then pay by UPI and send us the payment screenshot "
    "here. This link works for about 24 hours."
)
ORDER_CLOSED = "Online ordering is closed right now. Please try again during opening hours."
PAYMENT_PROOF_CONFIRMATION = "Got your payment for {ref} — we'll confirm your order shortly."
PAYMENT_NO_PENDING = (
    "We couldn't find a pending order for this number. Send *Order <store code>* to start one, "
    "then pay and share the screenshot."
)
PAYMENT_UNREADABLE = "Sorry, we couldn't read that image — please resend a clear screenshot."

# "order", "order sgtvl", "menu" — the whole message, so ordinary chatter never matches.
ORDER_INTENT_RE = re.compile(
    r"^\s*(?:order|menu)\b\s*([A-Za-z0-9][A-Za-z0-9_]{0,19})?\s*$", re.IGNORECASE
)
_TS_COLUMN = {
    MessageStatus.SENT: "sent_at",
    MessageStatus.DELIVERED: "delivered_at",
    MessageStatus.READ: "read_at",
    MessageStatus.FAILED: "failed_at",
}


def is_stop(text_body: str) -> bool:
    return " ".join(text_body.split()).casefold() in STOP_WORDS


def apply_status(engine: Engine, provider_name: str, update: StatusUpdate) -> bool:
    """Returns True if the message moved forward."""
    with admin_session(engine) as s:
        ref = s.execute(
            text(
                "SELECT tenant_id, message_id FROM message_ref "
                "WHERE provider = :p AND provider_msg_id = :id"
            ),
            {"p": provider_name, "id": update.provider_msg_id},
        ).first()
    if ref is None:
        return False
    tenant_id, message_id = ref[0], ref[1]
    new = MessageStatus(update.status)
    with tenant_session(engine, tenant_id) as s:
        row = s.execute(
            text("SELECT status FROM message WHERE id = :id FOR UPDATE"), {"id": message_id}
        ).first()
        if row is None or not status_advances(str(row[0]), new.value):
            return False
        column = _TS_COLUMN[new]
        extra = ", delivered_at = coalesce(delivered_at, :at)" if new is MessageStatus.READ else ""
        error = ", error = :error" if new is MessageStatus.FAILED else ""
        s.execute(
            text(
                f"UPDATE message SET status = :st, {column} = coalesce({column}, :at)"
                f"{extra}{error} WHERE id = :id"
            ),
            {"st": new.value, "at": update.at, "error": update.error, "id": message_id},
        )
    return True


def _first_time(engine: Engine, provider_name: str, provider_msg_id: str) -> bool:
    with admin_session(engine) as s:
        row = s.execute(
            text(
                "INSERT INTO inbound_event (provider, provider_msg_id) VALUES (:p, :id) "
                "ON CONFLICT DO NOTHING RETURNING provider_msg_id"
            ),
            {"p": provider_name, "id": provider_msg_id},
        ).first()
    return row is not None


def pickup_ref(text_body: str) -> str | None:
    """The first takeaway order ref in a guest's message, upper-cased."""
    match = PICKUP_REF_RE.search(text_body)
    return match.group(1).upper() if match else None


def split_ref(ref: str) -> tuple[str, str]:
    """``SGTVL-01-000013`` -> (store code ``SGTVL``, order ref ``01-000013``)."""
    store, _, order = ref.partition("-")
    return store, order


def order_intent(text_body: str) -> tuple[bool, str | None]:
    """``(is_order_intent, code_or_None)`` for ``Order <code>`` / bare ``order`` / ``menu``."""
    match = ORDER_INTENT_RE.match(text_body)
    if match is None:
        return False, None
    code = match.group(1)
    return True, code.upper() if code else None


def _recent_store_code(engine: Engine, phone_e164: str) -> str | None:
    """The store code this phone most recently asked about (a prior pickup request), for a bare
    ``order``/``menu`` with no code."""
    with admin_session(engine) as s:
        row = s.execute(
            text(
                "SELECT store_code FROM pickup_request WHERE phone_e164 = :p "
                "ORDER BY received_at DESC LIMIT 1"
            ),
            {"p": phone_e164},
        ).first()
    return str(row[0]) if row else None


def apply_order_intent(
    engine: Engine,
    provider: WhatsAppProvider,
    msg: InboundMessage,
    code: str | None,
    *,
    online_client: OnlineClient | None,
    flow_id: str | None,
    app_secret: bytes | None,
    order_mode: str = "link",
    default_store_code: str = "SGTVL",
) -> None:
    """Resolve the store and start ordering: send a web order link (``order_mode="link"``) or the
    in-chat Flow (``order_mode="flow"``), or a helpful text when something isn't ready. A message
    with no code falls back to the sender's recent store, then ``default_store_code``."""
    log = {"phone": mask_phone(msg.from_e164), "code": code, "mode": order_mode}
    flow_mode = order_mode == "flow"
    if online_client is None or (flow_mode and (not flow_id or not app_secret)):
        _best_effort_text(provider, msg.from_e164, ORDER_NOT_READY)
        logger.info("order intent, not configured", extra=log)
        return
    resolved = code or _recent_store_code(engine, msg.from_e164) or default_store_code
    stores: list[dict[str, Any]] = []
    if resolved:
        try:
            stores = online_client.find_stores(resolved)
        except OnlineClientError as exc:
            logger.warning("store lookup failed", extra={**log, "error": str(exc)[:200]})
    if len(stores) != 1:
        _best_effort_text(provider, msg.from_e164, ORDER_NO_STORE)
        logger.info("order intent unresolved", extra={**log, "matches": len(stores)})
        return
    store = stores[0]
    if not store.get("enabled", False):
        _best_effort_text(provider, msg.from_e164, ORDER_CLOSED)
        logger.info("order intent, store closed", extra=log)
        return
    tenant_id, outlet_id = str(store["tenant_id"]), str(store["outlet_id"])
    store_name = str(store.get("store_name") or "")
    if flow_mode:
        assert flow_id is not None and app_secret is not None  # guaranteed by the gate above
        token = flow_token.make(app_secret, tenant_id, outlet_id, msg.from_e164)
        try:
            provider.send_flow(
                msg.from_e164,
                flow_id,
                token,
                cta="Order now",
                screen="MENU",
                header=store_name or None,
                body=f"Order from {store_name}" if store_name else "Order takeaway",
            )
        except ProviderError as exc:
            logger.warning("flow message failed", extra={**log, "error": str(exc)[:200]})
            return
        logger.info("order flow sent", extra=log)
        return
    # link mode: mint a signed order link (carries the store + this phone) and send it.
    try:
        link = online_client.order_link(tenant_id, outlet_id, msg.from_e164)
    except OnlineClientError as exc:
        logger.warning("order-link failed", extra={**log, "error": str(exc)[:200]})
        _best_effort_text(provider, msg.from_e164, ORDER_NOT_READY)
        return
    url = str(link.get("url") or "")
    store_suffix = f" from {store_name}" if store_name else ""
    _best_effort_text(
        provider, msg.from_e164, ORDER_LINK_TEXT.format(store=store_suffix, url=url)
    )
    logger.info("order link sent", extra=log)


def _best_effort_text(provider: WhatsAppProvider, to: str, body: str) -> None:
    try:
        provider.send_text(to, body)
    except ProviderError as exc:
        logger.warning("text send failed", extra={"error": str(exc)[:200]})


def apply_pickup_request(
    engine: Engine, provider: WhatsAppProvider, msg: InboundMessage, ref: str
) -> bool:
    """Record the request; returns True if a confirmation was sent."""
    store, order = split_ref(ref)
    with admin_session(engine) as s:
        row = s.execute(
            text(
                """
                INSERT INTO pickup_request (ref, store_code, order_ref, phone_e164, received_at)
                VALUES (:ref, :store, :order, :phone, :at)
                ON CONFLICT (ref, phone_e164) DO UPDATE
                    SET received_at = GREATEST(pickup_request.received_at, EXCLUDED.received_at),
                        notified_at = NULL
                RETURNING id
                """
            ),
            {"ref": ref, "store": store, "order": order, "phone": msg.from_e164, "at": msg.at},
        ).one()
        request_id = row[0]
    # Claim the one confirmation before sending, so two concurrent messages can't both send it.
    with admin_session(engine) as s:
        claimed = s.execute(
            text(
                "UPDATE pickup_request SET confirmed_at = now() "
                "WHERE id = :id AND confirmed_at IS NULL RETURNING id"
            ),
            {"id": request_id},
        ).first()
    log = {"phone": mask_phone(msg.from_e164), "ref": ref}
    if claimed is None:
        logger.info("pickup request re-armed", extra=log)
        return False
    try:
        provider.send_text(msg.from_e164, PICKUP_CONFIRMATION.format(ref=ref))
    except ProviderError as exc:  # best effort; the request itself is recorded
        with admin_session(engine) as s:  # un-claim so a repeat message can confirm
            s.execute(
                text("UPDATE pickup_request SET confirmed_at = NULL WHERE id = :id"),
                {"id": request_id},
            )
        logger.warning("pickup confirmation failed", extra={**log, "error": str(exc)[:200]})
        return False
    logger.info("pickup request", extra=log)
    return True


def apply_payment_proof(
    engine: Engine,
    provider: WhatsAppProvider,
    msg: InboundMessage,
    *,
    online_client: OnlineClient,
) -> None:
    """Download the image the guest sent and attach it to their pending online order as the UPI
    payment proof. Best effort: a download failure or an unexpected order-service error replies with
    a gentle "resend" text; a 404 (no pending order) explains how to start one."""
    log = {"phone": mask_phone(msg.from_e164)}
    if msg.media_id is None:
        logger.warning("payment image without media id", extra=log)
        _best_effort_text(provider, msg.from_e164, PAYMENT_UNREADABLE)
        return
    try:
        content_type, data = provider.download_media(msg.media_id)
    except ProviderError as exc:
        logger.warning("media download failed", extra={**log, "error": str(exc)[:200]})
        _best_effort_text(provider, msg.from_e164, PAYMENT_UNREADABLE)
        return
    image_b64 = base64.b64encode(data).decode("ascii")
    try:
        result = online_client.attach_payment_proof(msg.from_e164, content_type, image_b64)
    except OnlineClientError as exc:
        if exc.status == 404:
            _best_effort_text(provider, msg.from_e164, PAYMENT_NO_PENDING)
            logger.info("payment proof, no pending order", extra=log)
            return
        logger.warning("payment proof attach failed", extra={**log, "error": str(exc)[:200]})
        _best_effort_text(provider, msg.from_e164, PAYMENT_UNREADABLE)
        return
    ref = str(result.get("ref") or "")
    _best_effort_text(provider, msg.from_e164, PAYMENT_PROOF_CONFIRMATION.format(ref=ref))
    logger.info("payment proof attached", extra={**log, "ref": ref})


def apply_inbound(
    engine: Engine,
    provider: WhatsAppProvider,
    msg: InboundMessage,
    *,
    online_client: OnlineClient | None = None,
    flow_id: str | None = None,
    flow_app_secret: bytes | None = None,
    order_mode: str = "link",
    default_store_code: str = "SGTVL",
) -> int:
    """Returns the number of tenants opted out by this message.

    Order of checks: STOP -> pickup ref -> image (payment proof) -> order intent -> ignore."""
    if not is_stop(msg.text):
        ref = pickup_ref(msg.text)
        if ref is not None:
            if _first_time(engine, provider.name, msg.provider_msg_id):
                apply_pickup_request(engine, provider, msg, ref)
            return 0
        if msg.kind == "image":
            # A photo is a UPI payment screenshot. Needs the order-service client; without it (not
            # configured) we degrade like order intent and ignore it.
            if online_client is not None and _first_time(
                engine, provider.name, msg.provider_msg_id
            ):
                apply_payment_proof(engine, provider, msg, online_client=online_client)
            return 0
        # Ordering reply. With the order-service client available, ANY other text starts ordering:
        # an explicit "Order <code>" uses that store; bare "order"/"menu" or ordinary chatter falls
        # back to the sender's recent store or the default, so we reply with a link instead of
        # asking for a code. Without the client (ordering not configured) we only answer an
        # explicit order intent, so we don't reply to every message.
        intent, code = order_intent(msg.text)
        if (online_client is not None or intent) and _first_time(
            engine, provider.name, msg.provider_msg_id
        ):
            apply_order_intent(
                engine,
                provider,
                msg,
                code,
                online_client=online_client,
                flow_id=flow_id,
                app_secret=flow_app_secret,
                order_mode=order_mode,
                default_store_code=default_store_code,
            )
        return 0
    if not _first_time(engine, provider.name, msg.provider_msg_id):
        return 0
    with admin_session(engine) as s:
        targets = customers.tenants_for_phone(s, msg.from_e164)
    opted_out = 0
    for tenant_id, customer_id in targets:
        with tenant_session(engine, tenant_id) as s:
            if customers.append_consent(
                s, tenant_id, customer_id, ConsentStatus.OPTED_OUT, ConsentSource.STOP_REPLY.value,
                note="WhatsApp reply",
            ):  # fmt: skip
                opted_out += 1
    if targets:
        try:
            provider.send_text(msg.from_e164, STOP_CONFIRMATION)
        except ProviderError as exc:  # best effort; the opt-out itself is recorded
            logger.warning("stop confirmation failed", extra={"error": str(exc)[:200]})
    logger.info("stop reply", extra={"phone": mask_phone(msg.from_e164), "tenants": len(targets),
                                     "opted_out": opted_out})  # fmt: skip
    return opted_out


def process(
    engine: Engine,
    provider: WhatsAppProvider,
    body: Any,
    *,
    online_client: OnlineClient | None = None,
    flow_id: str | None = None,
    flow_app_secret: bytes | None = None,
    order_mode: str = "link",
    default_store_code: str = "SGTVL",
) -> dict[str, int]:
    counts = {"statuses": 0, "updated": 0, "inbound": 0, "opted_out": 0}
    for event in provider.parse_webhook(body):
        if isinstance(event, StatusUpdate):
            counts["statuses"] += 1
            counts["updated"] += int(apply_status(engine, provider.name, event))
        else:
            counts["inbound"] += 1
            counts["opted_out"] += apply_inbound(
                engine,
                provider,
                event,
                online_client=online_client,
                flow_id=flow_id,
                flow_app_secret=flow_app_secret,
                order_mode=order_mode,
                default_store_code=default_store_code,
            )
    return counts
