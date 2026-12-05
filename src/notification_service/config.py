"""Service-specific settings (prefix ``SG_NOTIFY_``) and the WhatsApp provider secret loader.

Shared settings (DB, JWT issuer/audience, KMS key, region) come from ``sg_commons.config``.

The provider secret (Secrets Manager ``sg/notification-service/whatsapp``) is a JSON object::

    {"provider": "meta", "access_token": "...", "phone_number_id": "...",
     "app_secret": "...", "verify_token": "...", "graph_version": "v21.0"}

It is loaded like ``sg_commons.device_tokens.load_device_secret``: the env var
``SG_NOTIFY_WHATSAPP_SECRET_NAME`` holds the secret's NAME (not a partial ARN: IAM's
``name-??????`` grant only matches once Secrets Manager resolves a name to the full ARN), the
value is cached per process, a fake-provider config is used locally, and a deployed Lambda
(shared signing key configured) without it fails closed.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal
from functools import lru_cache
from typing import Any

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sg_commons.config import Settings, get_settings

SECRET_NAME_ENV = "SG_NOTIFY_WHATSAPP_SECRET_NAME"
FLOW_KEYS_SECRET_NAME_ENV = "SG_NOTIFY_FLOW_KEYS_SECRET_NAME"
DEV_PROVIDER_CONFIG: dict[str, Any] = {
    "provider": "fake",
    "access_token": "dev",
    "phone_number_id": "dev",
    "app_secret": "dev-only-app-secret",
    "verify_token": "dev-only-verify-token",
    "graph_version": "v21.0",
}


class NotifySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SG_NOTIFY_", env_file=".env", extra="ignore")

    whatsapp_secret_name: str | None = None
    queue_url: str | None = None  # scheduler -> SQS notify-send
    # Provider fee per message on top of Meta's rate (Gupshup quotes ~9 paise); used by estimates.
    provider_markup_paise: Decimal = Decimal("0")
    campaign_page_size: int = 500
    http_timeout_seconds: float = 10.0
    # WhatsApp storefront (Phase 2). These env vars are NOT SG_NOTIFY_-prefixed by design (they name
    # order-service resources), so they are bound by their literal names.
    order_online_url: str | None = Field(default=None, validation_alias="SG_ORDER_ONLINE_URL")
    order_flow_id: str | None = Field(default=None, validation_alias="SG_ORDER_FLOW_ID")
    # "link" = reply with a web order-page link (default); "flow" = send the in-chat WhatsApp Flow.
    order_mode: str = Field(default="link", validation_alias="SG_ORDER_MODE")
    # Store code used when a WhatsApp message names none (shared number, one storefront for now):
    # any unrecognised message gets this store's ordering link instead of a "type your code" prompt.
    default_store_code: str = Field(default="SGTVL", validation_alias="SG_DEFAULT_STORE_CODE")


@lru_cache
def get_notify_settings() -> NotifySettings:
    return NotifySettings()


_cached: dict[str, Any] | None = None


def load_provider_config(settings: Settings | None = None) -> dict[str, Any]:
    """The provider secret as a dict (see module docstring). Never log its values."""
    global _cached
    if _cached is None:
        settings = settings or get_settings()
        name = os.environ.get(SECRET_NAME_ENV)
        if name:
            import boto3  # type: ignore[import-untyped]

            client = boto3.client("secretsmanager", region_name=settings.aws_region)
            raw = client.get_secret_value(SecretId=name)["SecretString"]
            data: dict[str, Any] = json.loads(raw)
            _cached = data
        elif settings.kms_signing_key_id:
            raise RuntimeError(f"{SECRET_NAME_ENV} is not configured")
        else:
            _cached = dict(DEV_PROVIDER_CONFIG)
    return _cached


def reset_provider_config() -> None:
    global _cached
    _cached = None


def app_secret_bytes(settings: Settings | None = None) -> bytes:
    """The WhatsApp app secret (used as the flow_token / webhook-signature key), as bytes."""
    return str(load_provider_config(settings).get("app_secret") or "").encode()


_flow_key_cached: bytes | None = None


def _dev_flow_private_key() -> bytes:
    """A fresh RSA key for local/dev only (the Flow endpoint isn't reachable from Meta locally).
    Tests pass their own key in, so this is never used to decrypt a real Meta request."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def load_flow_private_key(settings: Settings | None = None) -> bytes:
    """The Flow endpoint's RSA private key PEM (Secrets Manager when
    ``SG_NOTIFY_FLOW_KEYS_SECRET_NAME`` is set; an ephemeral dev key locally; fail closed when
    deployed without it). The secret holds either a raw PEM or ``{"private_key_pem": "..."}``. The
    value is never logged."""
    global _flow_key_cached
    if _flow_key_cached is None:
        settings = settings or get_settings()
        name = os.environ.get(FLOW_KEYS_SECRET_NAME_ENV)
        if name:
            import boto3

            client = boto3.client("secretsmanager", region_name=settings.aws_region)
            raw = client.get_secret_value(SecretId=name)["SecretString"]
            pem = raw
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("private_key_pem"):
                    pem = str(parsed["private_key_pem"])
            except ValueError:
                pass
            _flow_key_cached = pem.encode() if isinstance(pem, str) else pem
        elif settings.kms_signing_key_id:
            raise RuntimeError(f"{FLOW_KEYS_SECRET_NAME_ENV} is not configured")
        else:
            _flow_key_cached = _dev_flow_private_key()
    return _flow_key_cached


def reset_flow_private_key() -> None:
    global _flow_key_cached
    _flow_key_cached = None
