"""Lazily-built, test-overridable runtime dependencies.

* engine / signer: as in the other services (the signer is only used for the shared key's public
  JWK, to verify admin tokens minted by restaurant-mgmt).
* provider: the WhatsApp adapter named by the provider secret (``config.load_provider_config``:
  Secrets Manager ``SG_NOTIFY_WHATSAPP_SECRET_NAME`` when deployed, fails closed without it; the
  fake provider locally).
* publisher: SQS ``SG_NOTIFY_QUEUE_URL`` (scheduler fan-out); a list double when unset locally.
"""

from __future__ import annotations

from sg_commons.config import get_settings
from sg_commons.crypto.signer import KmsSigner, LocalRsaSigner, Signer
from sg_commons.db import default_engine
from sqlalchemy import Engine

from ..config import (
    get_notify_settings,
    load_flow_private_key,
    load_provider_config,
)
from ..providers.base import WhatsAppProvider
from ..providers.registry import build_provider
from ..services.online_client import OnlineClient, SigV4OnlineClient
from ..services.queue import ListPublisher, Publisher, SqsPublisher

_engine: Engine | None = None
_signer: Signer | None = None
_provider: WhatsAppProvider | None = None
_publisher: Publisher | None = None
_online_client: OnlineClient | None = None
_flow_private_key: bytes | None = None


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = default_engine()
    return _engine


def get_signer() -> Signer:
    global _signer
    if _signer is None:
        settings = get_settings()
        if settings.kms_signing_key_id:
            _signer = KmsSigner(settings.kms_signing_key_id, region=settings.aws_region)
        else:
            _signer = LocalRsaSigner.ephemeral()  # local/dev only
    return _signer


def get_provider() -> WhatsAppProvider:
    global _provider
    if _provider is None:
        _provider = build_provider(
            load_provider_config(get_settings()),
            timeout=get_notify_settings().http_timeout_seconds,
        )
    return _provider


def get_publisher() -> Publisher:
    global _publisher
    if _publisher is None:
        url = get_notify_settings().queue_url
        if url:
            _publisher = SqsPublisher(url, get_settings().aws_region)
        elif get_settings().kms_signing_key_id:
            raise RuntimeError("SG_NOTIFY_QUEUE_URL is not configured")
        else:
            _publisher = ListPublisher()  # local/dev only
    return _publisher


def get_online_client() -> OnlineClient:
    global _online_client
    if _online_client is None:
        url = get_notify_settings().order_online_url
        if url:
            _online_client = SigV4OnlineClient(
                url,
                get_settings().aws_region,
                timeout=get_notify_settings().http_timeout_seconds,
            )
        else:
            raise RuntimeError("SG_ORDER_ONLINE_URL is not configured")
    return _online_client


def get_flow_private_key() -> bytes:
    global _flow_private_key
    if _flow_private_key is None:
        _flow_private_key = load_flow_private_key(get_settings())
    return _flow_private_key


def configure(
    *,
    engine: Engine | None = None,
    signer: Signer | None = None,
    provider: WhatsAppProvider | None = None,
    publisher: Publisher | None = None,
    online_client: OnlineClient | None = None,
    flow_private_key: bytes | None = None,
) -> None:
    global _engine, _signer, _provider, _publisher, _online_client, _flow_private_key
    if engine is not None:
        _engine = engine
    if signer is not None:
        _signer = signer
    if provider is not None:
        _provider = provider
    if publisher is not None:
        _publisher = publisher
    if online_client is not None:
        _online_client = online_client
    if flow_private_key is not None:
        _flow_private_key = flow_private_key


def reset() -> None:
    global _engine, _signer, _provider, _publisher, _online_client, _flow_private_key
    _engine = _signer = _provider = _publisher = None
    _online_client = _flow_private_key = None
