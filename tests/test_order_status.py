"""ORDER_STATUS: WhatsApp 'order accepted / rejected' texts, once per ticket+state."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from helpers import new_tenant, order_status_msg, phone
from notification_service.domain.contract import OrderStatusMessage, parse_message
from notification_service.providers.fake import FakeProvider
from notification_service.services import sender


def _texts(provider: FakeProvider) -> list[tuple[str, str | None]]:
    return [(m.to, m.text) for m in provider.sent if m.kind == "text"]


def _ref() -> str:
    return f"SGTVL-99-{uuid4().int % 1_000_000:06d}"


def test_contract_validation() -> None:
    t = uuid4()
    msg = parse_message(order_status_msg(t, "SGTVL-99-000012", "+919876543210"))
    assert isinstance(msg, OrderStatusMessage) and msg.state == "ACCEPTED"
    for bad in ({"state": "MAYBE"}, {"ref": "nope"}, {"phone": "12345"}, {"store_name": ""}):
        with pytest.raises(ValidationError):
            parse_message({**order_status_msg(t, "SGTVL-99-000012", "+919876543210"), **bad})


def test_accepted_sends_once(engine: Any, provider: FakeProvider, admin_url: str) -> None:
    t = new_tenant(admin_url)
    ref, to, tid = _ref(), phone(), uuid4()
    msg = order_status_msg(t, ref, to, "ACCEPTED", ticket_id=tid, ready_at="2026-12-03T14:00:00Z")
    assert sender.handle(engine, provider, msg) == "SENT"
    assert len(_texts(provider)) == 1
    who, body = _texts(provider)[0]
    assert who == to and ref in body and "confirmed" in body.lower()
    assert "19:30" in body  # 14:00 UTC -> 19:30 IST
    # redelivery: no second text
    assert sender.handle(engine, provider, msg) == "SKIPPED"
    assert len(_texts(provider)) == 1


def test_rejected_has_reason_but_block_is_generic(
    engine: Any, provider: FakeProvider, admin_url: str
) -> None:
    t = new_tenant(admin_url)
    # reject with a reason
    r1, to1 = _ref(), phone()
    assert (
        sender.handle(
            engine, provider, order_status_msg(t, r1, to1, "REJECTED", reason="Kitchen closed")
        )
        == "SENT"
    )
    body1 = _texts(provider)[-1][1] or ""
    assert "Sorry" in body1 and "Kitchen closed" in body1
    # block arrives as REJECTED with reason null -> neutral, no reason leaked
    r2, to2 = _ref(), phone()
    assert (
        sender.handle(engine, provider, order_status_msg(t, r2, to2, "REJECTED", reason=None))
        == "SENT"
    )
    body2 = _texts(provider)[-1][1] or ""
    assert "Sorry" in body2 and "block" not in body2.lower()


def test_accept_then_reject_are_separate(
    engine: Any, provider: FakeProvider, admin_url: str
) -> None:
    t, tid, to = new_tenant(admin_url), uuid4(), phone()
    ref = _ref()
    assert (
        sender.handle(engine, provider, order_status_msg(t, ref, to, "ACCEPTED", ticket_id=tid))
        == "SENT"
    )
    # same ticket, different state is a distinct notice
    assert (
        sender.handle(engine, provider, order_status_msg(t, ref, to, "REJECTED", ticket_id=tid))
        == "SENT"
    )
    assert len(_texts(provider)) == 2
