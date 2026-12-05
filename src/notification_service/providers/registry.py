"""Pick the adapter named by the provider secret's ``provider`` value."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .base import WhatsAppProvider
from .fake import FakeProvider
from .meta_cloud import (
    MediaTransport,
    MetaCloudProvider,
    Transport,
    urllib_media_transport,
    urllib_transport,
)

PROVIDERS = ("meta", "fake")


def build_provider(
    config: Mapping[str, Any],
    *,
    transport: Transport | None = None,
    media_transport: MediaTransport | None = None,
    timeout: float = 10.0,
) -> WhatsAppProvider:
    name = str(config.get("provider") or "").lower()
    if name == "meta":
        return MetaCloudProvider(
            config,
            transport or urllib_transport(timeout),
            media_transport=media_transport or urllib_media_transport(timeout),
        )
    if name == "fake":
        return FakeProvider(config)
    raise RuntimeError(f"unknown WhatsApp provider {name!r} (supported: {', '.join(PROVIDERS)})")
