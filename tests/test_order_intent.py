"""Inbound order intent: ``Order <CODE>`` / bare ``order``/``menu`` -> Flow message or helpful text.

``order_intent`` parsing is a pure unit; the send paths use the dedupe table, so they need the DB.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from helpers import FakeOnlineClient, phone
from notification_service.providers.base import InboundMessage
from notification_service.providers.fake import FakeProvider
from notification_service.services import flow_token, webhooks

APP_SECRET = b"flow-test-secret"
FLOW_ID = "1234567890"


@pytest.mark.parametrize(
    ("text", "intent", "code"),
    [
        ("Order SGTVL", True, "SGTVL"),
        ("order sgtvl", True, "SGTVL"),
        ("ORDER", True, None),
        ("menu", True, None),
        (" order  ", True, None),
        ("order now please", False, None),
        ("is the restaurant open?", False, None),
        ("SGTVL-01-000013", False, None),
        ("", False, None),
    ],
)
def test_order_intent_parsing(text: str, intent: bool, code: str | None) -> None:
    assert webhooks.order_intent(text) == (intent, code)


def _inbound(text: str, from_e164: str) -> InboundMessage:
    return InboundMessage(f"wamid.{uuid4().hex}", from_e164, text, datetime.now(UTC))


def _apply(
    engine: Any,
    provider: FakeProvider,
    msg: InboundMessage,
    client: Any,
    flow_id: str | None,
    order_mode: str = "flow",
) -> None:
    webhooks.apply_inbound(
        engine,
        provider,
        msg,
        online_client=client,
        flow_id=flow_id,
        flow_app_secret=APP_SECRET,
        order_mode=order_mode,
    )


def test_order_code_sends_link(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    tenant, outlet = str(uuid4()), str(uuid4())
    client = FakeOnlineClient(
        stores=[
            {
                "tenant_id": tenant,
                "outlet_id": outlet,
                "store_name": "Spice Garden",
                "code": "SGTVL",
                "enabled": True,
            }
        ]
    )
    _apply(engine, provider, _inbound("Order SGTVL", to), client, None, order_mode="link")
    texts = [r for r in provider.sent if r.kind == "text"]
    assert len(texts) == 1 and "app.sgtvl.rest/order/" in (texts[0].text or "")
    assert not [r for r in provider.sent if r.kind == "flow"]
    assert ("order_link", (tenant, outlet, to)) in client.calls


def test_chatter_sends_default_store_link(engine: Any, provider: FakeProvider) -> None:
    # Any message that names no store (bare chatter) falls back to the default store (SGTVL) and
    # gets an ordering link, instead of a "type your store code" prompt.
    to = phone()
    tenant, outlet = str(uuid4()), str(uuid4())
    client = FakeOnlineClient(
        stores=[
            {
                "tenant_id": tenant,
                "outlet_id": outlet,
                "store_name": "Spice Garden",
                "code": "SGTVL",
                "enabled": True,
            }
        ]
    )
    _apply(engine, provider, _inbound("hello there", to), client, None, order_mode="link")
    texts = [r for r in provider.sent if r.kind == "text"]
    assert len(texts) == 1 and "app.sgtvl.rest/order/" in (texts[0].text or "")
    assert ("find_stores", "SGTVL") in client.calls
    assert ("order_link", (tenant, outlet, to)) in client.calls


def test_link_mode_closed_store(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    client = FakeOnlineClient(
        stores=[
            {
                "tenant_id": str(uuid4()),
                "outlet_id": str(uuid4()),
                "store_name": "SG",
                "code": "SGTVL",
                "enabled": False,
            }
        ]
    )
    _apply(engine, provider, _inbound("Order SGTVL", to), client, None, order_mode="link")
    assert [r.text for r in provider.sent if r.kind == "text"] == [webhooks.ORDER_CLOSED]
    assert not any(c[0] == "order_link" for c in client.calls)


def test_order_code_sends_flow(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    tenant, outlet = str(uuid4()), str(uuid4())
    client = FakeOnlineClient(
        stores=[
            {
                "tenant_id": tenant,
                "outlet_id": outlet,
                "store_name": "Spice Garden",
                "code": "SGTVL",
                "enabled": True,
            }
        ]
    )
    _apply(engine, provider, _inbound("Order SGTVL", to), client, FLOW_ID)

    flows = [r for r in provider.sent if r.kind == "flow"]
    assert len(flows) == 1
    rec = flows[0]
    assert rec.to == to and rec.flow_id == FLOW_ID
    assert rec.cta == "Order now" and rec.screen == "MENU"
    assert rec.body == "Order from Spice Garden"
    claims = flow_token.verify(APP_SECRET, rec.flow_token or "")
    assert claims == {"tenant_id": tenant, "outlet_id": outlet, "phone": to}
    assert ("find_stores", "SGTVL") in client.calls


def test_disabled_store_sends_closed_text(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    tenant, outlet = str(uuid4()), str(uuid4())
    client = FakeOnlineClient(
        stores=[
            {
                "tenant_id": tenant,
                "outlet_id": outlet,
                "store_name": "SG",
                "code": "SGTVL",
                "enabled": False,
            }
        ]
    )
    _apply(engine, provider, _inbound("Order SGTVL", to), client, FLOW_ID)
    texts = [r for r in provider.sent if r.kind == "text"]
    assert [r.text for r in texts] == [webhooks.ORDER_CLOSED]
    assert not [r for r in provider.sent if r.kind == "flow"]


def test_unknown_code_sends_text(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    client = FakeOnlineClient(stores=[])  # resolves nothing
    _apply(engine, provider, _inbound("Order ZZZ", to), client, FLOW_ID)
    texts = [r for r in provider.sent if r.kind == "text"]
    assert [r.text for r in texts] == [webhooks.ORDER_NO_STORE]
    assert not [r for r in provider.sent if r.kind == "flow"]


def test_flow_not_configured_degrades(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    client = FakeOnlineClient(stores=[])
    _apply(engine, provider, _inbound("Order SGTVL", to), client, None)  # no flow id
    texts = [r for r in provider.sent if r.kind == "text"]
    assert [r.text for r in texts] == [webhooks.ORDER_NOT_READY]
    assert client.calls == []  # never reaches order-service


def test_order_intent_dedup(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    tenant, outlet = str(uuid4()), str(uuid4())
    client = FakeOnlineClient(
        stores=[
            {
                "tenant_id": tenant,
                "outlet_id": outlet,
                "store_name": "SG",
                "code": "SGTVL",
                "enabled": True,
            }
        ]
    )
    msg = _inbound("Order SGTVL", to)
    _apply(engine, provider, msg, client, FLOW_ID)
    _apply(engine, provider, msg, client, FLOW_ID)  # same provider_msg_id -> deduped
    assert len([r for r in provider.sent if r.kind == "flow"]) == 1
