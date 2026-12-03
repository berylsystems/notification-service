"""Takeaway "order ready": an inbound WhatsApp message quoting the order ref records a
pickup_request and gets one confirmation; a READY queue message texts every guest who asked
within 24 h, exactly once; STOP still wins; nobody asked -> nothing sent (no paid template)."""

from __future__ import annotations

import time
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from helpers import (
    admin_exec,
    admin_fetch,
    consent_msg,
    meta_inbound,
    new_tenant,
    phone,
    ready_msg,
    signed_webhook,
)
from notification_service.domain.contract import ReadyMessage, parse_message
from notification_service.providers.base import PermanentProviderError, TransientProviderError
from notification_service.providers.fake import FakeProvider
from notification_service.services import sender
from notification_service.services.webhooks import (
    PICKUP_CONFIRMATION,
    STOP_CONFIRMATION,
    pickup_ref,
    split_ref,
)


def _ref() -> str:
    return f"T{uuid4().hex[:12].upper()}-01-000013"  # unique per test (shared DB)


def _prefilled(ref: str) -> str:
    return f"Hi! Please message me when my order {ref} at Shanmuga Gounder is ready for pickup."


def _requests(admin_url: str, ref: str) -> list[Any]:
    return admin_fetch(
        admin_url,
        "SELECT ref, phone_e164, received_at, confirmed_at, notified_at, tenant_id, "
        "store_code, order_ref "
        "FROM pickup_request WHERE ref = :r ORDER BY received_at",
        r=ref,
    )


def _texts(provider: FakeProvider) -> list[tuple[str, str | None]]:
    return [(r.to, r.text) for r in provider.sent if r.kind == "text"]


def _ready_text(ref: str, store: str = "Shanmuga Gounder") -> str:
    return f"Your order {ref} at {store} is ready for pickup."


# ---- parsing ----


def test_pickup_ref_extraction() -> None:
    assert pickup_ref(_prefilled("SGTVL-01-000013")) == "SGTVL-01-000013"
    assert pickup_ref("ready? sgtvl-01-000013 thanks") == "SGTVL-01-000013"
    assert pickup_ref("MY_STORE2-02-123456") == "MY_STORE2-02-123456"
    assert pickup_ref("hi, is the restaurant open?") is None
    assert pickup_ref("SGTVL-1-000013") is None  # device part is two digits
    assert pickup_ref("SGTVL-01-0000131") is None  # bill part is exactly six digits


def test_split_ref() -> None:
    assert split_ref("SGTVL-01-000013") == ("SGTVL", "01-000013")
    assert split_ref("MY_STORE2-02-123456") == ("MY_STORE2", "02-123456")


def test_ready_contract_validation() -> None:
    t = uuid4()
    msg = parse_message(ready_msg(t, "SGTVL-01-000013"))
    assert isinstance(msg, ReadyMessage) and msg.store_name == "Shanmuga Gounder"
    for bad in ({"ref": "not a ref"}, {"store_name": ""}, {"v": 2}, {"ticket_id": "x"}):
        with pytest.raises(ValidationError):
            parse_message({**ready_msg(t, "SGTVL-01-000013"), **bad})


# ---- inbound ----


def test_ref_message_records_request_and_confirms_once(
    admin_url: str, provider: FakeProvider, wired: object
) -> None:
    ref, to = _ref(), phone()
    status, body = signed_webhook(meta_inbound(to, _prefilled(ref.lower()), "wamid.pk.1"))
    assert status == 200 and body["counts"]["inbound"] == 1
    rows = _requests(admin_url, ref)  # stored upper-case
    assert len(rows) == 1
    row = rows[0]
    assert (row.phone_e164, row.notified_at, row.tenant_id) == (to, None, None)
    # store code and order reference saved against the guest's number
    assert (row.store_code, row.order_ref) == (ref.split("-", 1)[0], "01-000013")
    assert row.confirmed_at is not None
    assert _texts(provider) == [(to, PICKUP_CONFIRMATION.format(ref=ref))]
    assert PICKUP_CONFIRMATION.format(ref=ref) == (
        f"Thanks! We'll message you here when order {ref} is ready."
    )

    # provider retries the same webhook: no second reply
    signed_webhook(meta_inbound(to, _prefilled(ref), "wamid.pk.1"))
    assert len(_texts(provider)) == 1
    # the guest sends it again (new message): still only one confirmation
    signed_webhook(meta_inbound(to, _prefilled(ref)))
    assert len(_texts(provider)) == 1
    assert len(_requests(admin_url, ref)) == 1


def test_stop_wins_and_is_not_a_ref(
    admin_url: str, engine: Any, provider: FakeProvider, wired: object
) -> None:
    t = new_tenant(admin_url)
    to = phone()
    sender.handle(engine, provider, consent_msg(t, to))
    status, body = signed_webhook(meta_inbound(to, "STOP"))
    assert status == 200 and body["counts"]["opted_out"] == 1
    assert _texts(provider) == [(to, STOP_CONFIRMATION)]
    assert (
        admin_fetch(admin_url, "SELECT count(*) FROM pickup_request WHERE phone_e164 = :p", p=to)[
            0
        ][0]
        == 0
    )


def test_chatter_without_ref_is_ignored(
    provider: FakeProvider, wired: object, admin_url: str
) -> None:
    to = phone()
    signed_webhook(meta_inbound(to, "hi, is the restaurant open?"))
    assert provider.sent == []
    assert (
        admin_fetch(admin_url, "SELECT count(*) FROM pickup_request WHERE phone_e164 = :p", p=to)[
            0
        ][0]
        == 0
    )


def test_confirmation_failure_is_best_effort(
    admin_url: str, provider: FakeProvider, wired: object
) -> None:
    ref, to = _ref(), phone()
    provider.fail_next.append(PermanentProviderError("bad number"))
    assert signed_webhook(meta_inbound(to, _prefilled(ref)))[0] == 200
    row = _requests(admin_url, ref)[0]
    assert row.confirmed_at is None  # un-claimed so the next message can confirm
    signed_webhook(meta_inbound(to, _prefilled(ref)))
    assert _texts(provider) == [(to, PICKUP_CONFIRMATION.format(ref=ref))]


# ---- READY ----


def test_ready_within_24h_sends_once(
    admin_url: str, engine: Any, provider: FakeProvider, wired: object
) -> None:
    t = new_tenant(admin_url)
    ref, to = _ref(), phone()
    signed_webhook(meta_inbound(to, _prefilled(ref), ts=int(time.time()) - 23 * 3600))
    provider.sent.clear()

    msg = ready_msg(t, ref.lower())  # matched case-insensitively
    assert sender.handle(engine, provider, msg) == "SENT"
    assert _texts(provider) == [(to, _ready_text(ref))]
    assert [r.kind for r in provider.sent] == ["text"]  # never a template
    row = _requests(admin_url, ref)[0]
    assert row.notified_at is not None and row.tenant_id == t

    # redelivered READY: nothing new
    assert sender.handle(engine, provider, msg) == "SKIPPED"
    assert len(provider.sent) == 1


def test_ready_after_25h_skips(
    admin_url: str, engine: Any, provider: FakeProvider, wired: object
) -> None:
    t = new_tenant(admin_url)
    ref, to = _ref(), phone()
    signed_webhook(meta_inbound(to, _prefilled(ref), ts=int(time.time()) - 25 * 3600))
    provider.sent.clear()
    assert sender.handle(engine, provider, ready_msg(t, ref)) == "SKIPPED"
    assert provider.sent == []
    assert _requests(admin_url, ref)[0].notified_at is None


def test_ready_without_request_skips(admin_url: str, engine: Any, provider: FakeProvider) -> None:
    t = new_tenant(admin_url)
    assert sender.handle(engine, provider, ready_msg(t, _ref())) == "SKIPPED"
    assert provider.sent == []


def test_ready_sends_to_every_recent_requester(
    admin_url: str, engine: Any, provider: FakeProvider, wired: object
) -> None:
    t = new_tenant(admin_url)
    ref, a, b, old = _ref(), phone(), phone(), phone()
    now = int(time.time())
    signed_webhook(meta_inbound(a, _prefilled(ref), ts=now - 600))
    signed_webhook(meta_inbound(b, _prefilled(ref), ts=now - 60))
    signed_webhook(meta_inbound(old, _prefilled(ref), ts=now - 30 * 3600))
    provider.sent.clear()
    assert sender.handle(engine, provider, ready_msg(t, ref)) == "SENT"
    assert _texts(provider) == [(b, _ready_text(ref)), (a, _ready_text(ref))]  # newest first


def test_repeat_request_after_notification_rearms(
    admin_url: str, engine: Any, provider: FakeProvider, wired: object
) -> None:
    t = new_tenant(admin_url)
    ref, to = _ref(), phone()
    signed_webhook(meta_inbound(to, _prefilled(ref)))
    assert sender.handle(engine, provider, ready_msg(t, ref)) == "SENT"
    provider.sent.clear()

    signed_webhook(meta_inbound(to, _prefilled(ref)))  # asks again
    assert provider.sent == []  # no second confirmation
    row = _requests(admin_url, ref)[0]
    assert row.notified_at is None and row.confirmed_at is not None
    assert sender.handle(engine, provider, ready_msg(t, ref)) == "SENT"
    assert _texts(provider) == [(to, _ready_text(ref))]


def test_ready_transient_error_retries_only_unsent(
    admin_url: str, engine: Any, provider: FakeProvider, wired: object
) -> None:
    t = new_tenant(admin_url)
    ref, a, b = _ref(), phone(), phone()
    now = int(time.time())
    signed_webhook(meta_inbound(a, _prefilled(ref), ts=now - 600))
    signed_webhook(meta_inbound(b, _prefilled(ref), ts=now - 60))
    provider.sent.clear()
    provider.fail_next.append(TransientProviderError("HTTP 503", code="503"))  # b (newest) fails
    msg = ready_msg(t, ref)
    with pytest.raises(TransientProviderError):
        sender.handle(engine, provider, msg)
    assert _texts(provider) == [(a, _ready_text(ref))]
    assert sender.handle(engine, provider, msg) == "SENT"  # SQS redelivery
    assert _texts(provider) == [(a, _ready_text(ref)), (b, _ready_text(ref))]


def test_ready_permanent_error_marks_handled(
    admin_url: str, engine: Any, provider: FakeProvider, wired: object
) -> None:
    t = new_tenant(admin_url)
    ref, to = _ref(), phone()
    signed_webhook(meta_inbound(to, _prefilled(ref)))
    provider.sent.clear()
    provider.fail_next.append(PermanentProviderError("not on WhatsApp"))
    msg = ready_msg(t, ref)
    assert sender.handle(engine, provider, msg) == "FAILED"
    assert sender.handle(engine, provider, msg) == "SKIPPED"
    assert provider.sent == []


def test_received_at_never_moves_backwards(
    admin_url: str, provider: FakeProvider, wired: object
) -> None:
    ref, to = _ref(), phone()
    now = int(time.time())
    signed_webhook(meta_inbound(to, _prefilled(ref), ts=now))
    signed_webhook(meta_inbound(to, _prefilled(ref), ts=now - 3600))  # late, out-of-order
    assert int(_requests(admin_url, ref)[0].received_at.timestamp()) == now
    admin_exec(admin_url, "DELETE FROM pickup_request WHERE ref = :r", r=ref)
