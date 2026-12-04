"""The in-WhatsApp ordering Flow data endpoint (``POST /flows/order``), Phase 2.

Meta drives the Flow by POSTing an **encrypted** request (see :mod:`.flow_crypto`) whose plaintext
is ``{version, action, screen?, data?, flow_token?}``. This module turns a *decrypted* request into
the *plaintext* response dict; the route (:mod:`..api.app`) does the decrypt/encrypt and the
signature check.

Actions:

* ``ping`` -> ``{"data": {"status": "active"}}`` (Meta health check; no token).
* a request carrying ``data.error_message`` -> ``{"data": {"acknowledged": true}}`` (Meta's
  client-side error report).
* otherwise the ``flow_token`` is verified (-> tenant, outlet, phone); an invalid/expired token
  ends the Flow on a friendly terminal screen instead of 500ing.
* ``INIT`` -> load the store menu from order-service -> ``{"screen": "MENU", "data": …}``.
* ``data_exchange`` from ``MENU`` -> price the chosen lines (``/quote``) -> ``REVIEW``.
* ``data_exchange`` from ``REVIEW`` -> place the order (``/orders``, idempotency key = the flow
  token, phone from the token) -> terminal ``SUCCESS`` with ``extension_message_response``.

**Flow JSON coupling (documented assumption).** Because the menu is dynamic, the Flow form's chosen
quantities are read from ``data`` as either ``data["lines"] = [{item_id, qty}, …]`` or
``data["quantities"] = {item_id: qty}``; both are accepted. ``flows/order_flow.json`` is minimal and
will be refined on Meta — the endpoint protocol here is the contract that matters.
"""

from __future__ import annotations

from typing import Any

from aws_lambda_powertools import Logger

from . import flow_crypto, flow_token
from .online_client import OnlineClient, OnlineClientError

logger = Logger(service="notification-service", child=True)

_RUPEE = "₹"  # ₹
_EXPIRED_MSG = (
    "This ordering link has expired. Please scan the QR at the store or send "
    "*Order <store code>* to start again."
)
_UPSTREAM_MSG = "Sorry, we couldn't reach the restaurant just now. Please try again in a moment."


def _price_label(amount: Any) -> str:
    return f"{_RUPEE}{amount}"


def _lines_from_data(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Chosen quantities from the Flow form -> ``[{item_id, qty}]`` (qty > 0 only)."""
    out: list[dict[str, Any]] = []
    raw = data.get("lines")
    if isinstance(raw, list):
        for item in raw:
            try:
                qty = int(item.get("qty", 0))
                item_id = str(item["item_id"])
            except (KeyError, TypeError, ValueError):
                continue
            if qty > 0:
                out.append({"item_id": item_id, "qty": qty})
        return out
    quantities = data.get("quantities")
    if isinstance(quantities, dict):
        for item_id, value in quantities.items():
            try:
                qty = int(value)
            except (TypeError, ValueError):
                continue
            if qty > 0:
                out.append({"item_id": str(item_id), "qty": qty})
    return out


def _menu_screen(menu: dict[str, Any]) -> dict[str, Any]:
    store = menu.get("store") or {}
    items = [
        {
            "id": str(item.get("id")),
            "title": str(item.get("name") or ""),
            "description": str(item.get("description") or ""),
            "price_label": _price_label(item.get("price")),
        }
        for item in menu.get("items") or []
    ]
    return {"screen": "MENU", "data": {"store_name": str(store.get("name") or ""), "items": items}}


def _review_screen(quote: dict[str, Any]) -> dict[str, Any]:
    lines = [
        {
            "item_id": str(line.get("item_id")),
            "name": str(line.get("name") or ""),
            "qty": int(line.get("qty") or 0),
            "line_label": f"{line.get('qty')} × {line.get('name')}",
            "line_total_label": _price_label(line.get("line_total")),
        }
        for line in quote.get("lines") or []
    ]
    return {
        "screen": "REVIEW",
        "data": {
            "lines": lines,
            "subtotal_label": _price_label(quote.get("subtotal")),
            "promo_discount_label": _price_label(quote.get("promo_discount")),
            "total_label": _price_label(quote.get("total")),
        },
    }


def _terminal(
    message: str, *, flow_token_value: str = "", ref: str | None = None
) -> dict[str, Any]:
    params: dict[str, Any] = {"flow_token": flow_token_value}
    if ref is not None:
        params["ref"] = ref
    else:
        params["error_message"] = message
    return {"screen": "SUCCESS", "data": {"extension_message_response": {"params": params}}}


def process_flow(
    *,
    request: dict[str, Any],
    online_client: OnlineClient,
    app_secret: bytes,
    now: Any | None = None,
) -> dict[str, Any]:
    """Map a decrypted Flow request to a plaintext Flow response (see module docstring)."""
    action = request.get("action")
    if action == "ping":
        return {"data": {"status": "active"}}

    data = request.get("data")
    data = data if isinstance(data, dict) else {}
    if data.get("error_message"):
        return {"data": {"acknowledged": True}}

    token = str(request.get("flow_token") or "")
    claims = flow_token.verify(app_secret, token, now=now)
    if claims is None:
        logger.warning("flow token invalid or expired")
        return _terminal(_EXPIRED_MSG)
    tenant_id, outlet_id, phone = claims["tenant_id"], claims["outlet_id"], claims["phone"]

    try:
        if action == "INIT":
            menu = online_client.get_menu(tenant_id, outlet_id)
            return _menu_screen(menu)

        if action == "data_exchange":
            screen = request.get("screen")
            if screen == "MENU":
                lines = _lines_from_data(data)
                if not lines:
                    return _terminal("Please choose at least one item.", flow_token_value=token)
                quote = online_client.quote(tenant_id, outlet_id, lines)
                return _review_screen(quote)
            if screen == "REVIEW":
                lines = _lines_from_data(data)
                order = online_client.place_order(
                    tenant_id,
                    outlet_id,
                    idempotency_key=token,
                    phone=phone,
                    name=str(data.get("name") or ""),
                    pickup_at=(str(data["pickup_at"]) if data.get("pickup_at") else None),
                    note=(str(data["note"]) if data.get("note") else None),
                    lines=lines,
                )
                logger.info("online order placed", extra={"ref": order.get("ref")})
                return _terminal(
                    "Order placed.", flow_token_value=token, ref=str(order.get("ref") or "")
                )
    except OnlineClientError as exc:
        if exc.status == 409 and "ordering-closed" in str(exc):
            return _terminal(
                "Sorry, online ordering just closed. Please try again later.",
                flow_token_value=token,
            )
        logger.warning("online call failed in flow", extra={"error": str(exc)[:200]})
        return _terminal("Sorry, something went wrong. Please try again.", flow_token_value=token)

    logger.warning(
        "unhandled flow request", extra={"action": action, "screen": request.get("screen")}
    )
    return _terminal("Something went wrong. Please try again.", flow_token_value=token)


def handle(
    body: dict[str, Any],
    *,
    private_key_pem: bytes,
    online_client: OnlineClient,
    app_secret: bytes,
    now: Any | None = None,
) -> str:
    """Decrypt a Flow request, process it, and return the encrypted (base64) response body.

    Raises :class:`.flow_crypto.FlowCryptoError` if the request cannot be decrypted (the route maps
    that to Meta's 421 "refresh the public key"). Upstream order-service failures degrade to a
    friendly terminal screen rather than erroring."""
    request, aes_key, iv = flow_crypto.decrypt_request(private_key_pem, body)
    try:
        response = process_flow(
            request=request, online_client=online_client, app_secret=app_secret, now=now
        )
    except OnlineClientError as exc:
        logger.warning("flow upstream failure", extra={"error": str(exc)[:200]})
        response = _terminal(_UPSTREAM_MSG, flow_token_value=str(request.get("flow_token") or ""))
    return flow_crypto.encrypt_response(response, aes_key, iv)
