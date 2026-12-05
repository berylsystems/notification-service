"""Inbound image = UPI payment screenshot: download the media, attach it to the sender's pending
online order via order-service, and reply. Mirrors the order-intent tests (FakeProvider +
FakeOnlineClient). Inbound checks: STOP -> pickup ref -> image -> order intent -> ignore."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from helpers import (
    FakeOnlineClient,
    consent_msg,
    meta_inbound,
    meta_inbound_image,
    new_tenant,
    phone,
    provider_config,
)
from notification_service.providers.base import (
    InboundMessage,
    MediaTooLargeError,
)
from notification_service.providers.fake import FakeProvider
from notification_service.providers.meta_cloud import MAX_MEDIA_BYTES, MetaCloudProvider
from notification_service.services import sender, webhooks
from notification_service.services.online_client import OnlineClientError

MEDIA_ID = "media.123"


def _image(from_e164: str, *, caption: str = "", media_id: str = MEDIA_ID) -> InboundMessage:
    return InboundMessage(
        f"wamid.img.{uuid4().hex}",
        from_e164,
        caption,
        datetime.now(UTC),
        kind="image",
        media_id=media_id,
        media_mime="image/jpeg",
    )


def _texts(provider: FakeProvider) -> list[str]:
    return [r.text or "" for r in provider.sent if r.kind == "text"]


def _attach_calls(client: FakeOnlineClient) -> list[dict[str, Any]]:
    return [c[1] for c in client.calls if c[0] == "attach_payment_proof"]


# ---- parsing ----


def test_parse_image_webhook() -> None:
    provider = FakeProvider(provider_config())
    events = provider.parse_webhook(
        meta_inbound_image("+919800000001", "media.abc", "image/png", caption="Payment for order")
    )
    assert len(events) == 1
    msg = events[0]
    assert isinstance(msg, InboundMessage)
    assert msg.kind == "image"
    assert msg.media_id == "media.abc"
    assert msg.media_mime == "image/png"
    assert msg.text == "Payment for order"  # caption carried as text
    assert msg.from_e164 == "+919800000001"


def test_parse_text_webhook_still_text() -> None:
    provider = FakeProvider(provider_config())
    events = provider.parse_webhook(meta_inbound("+919800000002", "hello"))
    assert len(events) == 1 and isinstance(events[0], InboundMessage)
    assert events[0].kind == "text" and events[0].media_id is None


# ---- apply_inbound: image = payment proof ----


def test_image_downloads_and_attaches(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    client = FakeOnlineClient(
        payment_proof={"ref": "SGTVL-99-000042", "outlet_id": str(uuid4()), "store_name": "SG"}
    )
    webhooks.apply_inbound(engine, provider, _image(to), online_client=client)

    assert provider.downloaded == [MEDIA_ID]
    attaches = _attach_calls(client)
    assert len(attaches) == 1
    payload = attaches[0]
    assert payload["phone"] == to
    assert payload["content_type"] == provider.media_content_type
    assert payload["image_b64"] == base64.b64encode(provider.media_bytes).decode("ascii")
    assert _texts(provider) == [
        webhooks.PAYMENT_PROOF_CONFIRMATION.format(ref="SGTVL-99-000042")
    ]
    assert "SGTVL-99-000042" in _texts(provider)[0]


def test_no_pending_order(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    client = FakeOnlineClient(
        payment_proof_error=OnlineClientError("no pending order", status=404)
    )
    webhooks.apply_inbound(engine, provider, _image(to), online_client=client)

    assert provider.downloaded == [MEDIA_ID]  # downloaded, then order-service said 404
    assert _texts(provider) == [webhooks.PAYMENT_NO_PENDING]


def test_oversize_media_gentle_error(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    provider.fail_download.append(MediaTooLargeError("too big"))
    client = FakeOnlineClient()
    webhooks.apply_inbound(engine, provider, _image(to), online_client=client)

    assert _texts(provider) == [webhooks.PAYMENT_UNREADABLE]
    assert _attach_calls(client) == []  # never reached order-service


def test_image_dedup(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    client = FakeOnlineClient()
    msg = _image(to)
    webhooks.apply_inbound(engine, provider, msg, online_client=client)
    webhooks.apply_inbound(engine, provider, msg, online_client=client)  # same id -> deduped

    assert provider.downloaded == [MEDIA_ID]
    assert len(_attach_calls(client)) == 1


def test_image_without_client_is_ignored(engine: Any, provider: FakeProvider) -> None:
    to = phone()
    webhooks.apply_inbound(engine, provider, _image(to), online_client=None)
    assert provider.downloaded == []
    assert provider.sent == []


def test_text_still_flows_to_order_intent(engine: Any, provider: FakeProvider) -> None:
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
    msg = InboundMessage(f"wamid.{uuid4().hex}", to, "Order SGTVL", datetime.now(UTC))
    webhooks.apply_inbound(engine, provider, msg, online_client=client, order_mode="link")

    assert provider.downloaded == []
    assert _attach_calls(client) == []
    texts = _texts(provider)
    assert len(texts) == 1 and "app.sgtvl.rest/order/" in texts[0]


def test_stop_wins_over_image_caption(
    admin_url: str, engine: Any, provider: FakeProvider
) -> None:
    t = new_tenant(admin_url)
    to = phone()
    sender.handle(engine, provider, consent_msg(t, to))  # make this phone a customer
    provider.sent.clear()

    client = FakeOnlineClient()
    opted_out = webhooks.apply_inbound(
        engine, provider, _image(to, caption="STOP"), online_client=client
    )

    assert opted_out == 1
    assert _texts(provider) == [webhooks.STOP_CONFIRMATION]
    assert provider.downloaded == []  # STOP short-circuits before the image is fetched
    assert _attach_calls(client) == []


# ---- MetaCloudProvider.download_media (two Graph GETs + size cap) ----


def _media_transport(responses: list[tuple[int, bytes]]) -> Any:
    calls: list[tuple[str, dict[str, str]]] = []

    def get(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        calls.append((url, headers))
        return responses.pop(0)

    get.calls = calls  # type: ignore[attr-defined]
    return get


def _post_stub(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    return 200, b"{}"


def test_download_media_fetches_bytes() -> None:
    transport = _media_transport(
        [
            (200, json.dumps({"url": "https://media.cdn/abc", "mime_type": "image/png"}).encode()),
            (200, b"the-image-bytes"),
        ]
    )
    provider = MetaCloudProvider(
        provider_config("meta"), transport=_post_stub, media_transport=transport
    )
    content_type, data = provider.download_media("MID42")

    assert content_type == "image/png"
    assert data == b"the-image-bytes"
    first_url, first_headers = transport.calls[0]
    assert first_url == "https://graph.facebook.com/v21.0/MID42"
    assert first_headers["Authorization"] == "Bearer test-token"
    assert transport.calls[1][0] == "https://media.cdn/abc"


def test_download_media_rejects_oversize() -> None:
    transport = _media_transport(
        [
            (200, json.dumps({"url": "https://media.cdn/big", "mime_type": "image/jpeg"}).encode()),
            (200, b"x" * (MAX_MEDIA_BYTES + 1)),
        ]
    )
    provider = MetaCloudProvider(
        provider_config("meta"), transport=_post_stub, media_transport=transport
    )
    with pytest.raises(MediaTooLargeError):
        provider.download_media("BIG")
