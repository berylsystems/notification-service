"""Test helpers: seeding, minting admin tokens, calling the HTTP router, signed webhooks,
plus Flow (Phase 2) crypto emulation and a fake order-service client."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any
from uuid import UUID, uuid4

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sg_commons.config import get_settings
from sg_commons.crypto import tokens
from sg_commons.crypto.signer import LocalRsaSigner
from sg_commons.db import make_engine
from sqlalchemy import text

from notification_service.api import app as api
from notification_service.services.online_client import OnlineClient

APP_SECRET = "test-app-secret"
VERIFY_TOKEN = "test-verify-token"
ALL_NOTIFY = ["notify:read", "notify:write"]


def provider_config(provider: str = "fake") -> dict[str, str]:
    return {
        "provider": provider,
        "access_token": "test-token",
        "phone_number_id": "1234567890",
        "app_secret": APP_SECRET,
        "verify_token": VERIFY_TOKEN,
        "graph_version": "v21.0",
    }


def admin_exec(admin_url: str, sql: str, **params: object) -> None:
    engine = make_engine(admin_url)
    with engine.begin() as conn:
        conn.execute(text(sql), params)
    engine.dispose()


def admin_fetch(admin_url: str, sql: str, **params: object) -> list[Any]:
    engine = make_engine(admin_url)
    with engine.begin() as conn:
        rows = list(conn.execute(text(sql), params).all())
    engine.dispose()
    return rows


def new_tenant(admin_url: str, *, approve_platform: bool = True) -> UUID:
    tid = uuid4()
    admin_exec(
        admin_url,
        "INSERT INTO tenant (id, slug, name) VALUES (:id, :s, :s)",
        id=tid,
        s=f"t-{tid.hex[:12]}",
    )
    if approve_platform:
        admin_exec(admin_url, "UPDATE wa_template SET status = 'APPROVED' WHERE tenant_id IS NULL")
    return tid


def add_template(
    admin_url: str,
    tenant_id: UUID | None,
    code: str,
    *,
    category: str = "MARKETING",
    status: str = "APPROVED",
    name: str | None = None,
) -> None:
    admin_exec(
        admin_url,
        "INSERT INTO wa_template (tenant_id, code, provider_template_name, category, status) "
        "VALUES (:t, :c, :n, :cat, :st)",
        t=tenant_id,
        c=code,
        n=name or code.lower(),
        cat=category,
        st=status,
    )


def phone() -> str:
    return "+9198" + str(uuid4().int)[:8]


def send_msg(tenant_id: UUID, to: str, purpose: str = "BILL", **extra: Any) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "v": 1,
        "type": "SEND",
        "purpose": purpose,
        "tenant_id": str(tenant_id),
        "outlet_id": None,
        "to": to,
        "template_code": {"BILL": "BILL", "OTP": "OTP", "STAFF": "STAFF_COUNT_DUE"}.get(
            purpose, "PROMO_WEEKEND"
        ),
        "language": "en",
        "params": ["Andheri Foods", "A-0001", "540.00"],
        "buttons": [],
        "ref_type": "pos_ticket",
        "ref_id": str(uuid4()),
    }
    msg.update(extra)
    return msg


def ready_msg(tenant_id: UUID, ref: str, store_name: str = "Shanmuga Gounder") -> dict[str, Any]:
    return {
        "v": 1,
        "type": "READY",
        "tenant_id": str(tenant_id),
        "outlet_id": str(uuid4()),
        "ticket_id": str(uuid4()),
        "ref": ref,
        "store_name": store_name,
    }


def order_status_msg(
    tenant_id: UUID,
    ref: str,
    to: str,
    state: str = "ACCEPTED",
    *,
    ticket_id: UUID | None = None,
    store_name: str = "Shanmuga Gounder",
    **extra: Any,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "v": 1,
        "type": "ORDER_STATUS",
        "tenant_id": str(tenant_id),
        "outlet_id": str(uuid4()),
        "ticket_id": str(ticket_id or uuid4()),
        "ref": ref,
        "phone": to,
        "state": state,
        "store_name": store_name,
    }
    msg.update(extra)
    return msg


def consent_msg(tenant_id: UUID, to: str, status: str = "OPTED_IN", **extra: Any) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "v": 1,
        "type": "CONSENT",
        "tenant_id": str(tenant_id),
        "phone": to,
        "name": "Ravi",
        "status": status,
        "source": "POS",
        "outlet_id": None,
        "actor_id": None,
    }
    msg.update(extra)
    return msg


# ---- tokens ----


def admin_token(signer: LocalRsaSigner, tenant_id: UUID, perms: list[str]) -> str:
    s = get_settings()
    token, _ = tokens.encode_access_token(
        signer,
        subject=str(uuid4()),
        tenant_id=str(tenant_id),
        tenant_slug="x",
        email="boss@x.test",
        issuer=s.jwt_issuer,
        audience=s.jwt_audience,
        ttl_seconds=600,
        extra_claims={"roles": [], "permissions": perms},
    )
    return token


# ---- HTTP ----


def _event(
    method: str,
    path: str,
    body: Any,
    token: str | None,
    headers: dict[str, str] | None,
    raw_body: str | None = None,
) -> dict[str, Any]:
    hdrs = {"content-type": "application/json", **(headers or {})}
    if token:
        hdrs["authorization"] = f"Bearer {token}"
    path, _, query = path.partition("?")
    params = dict(p.split("=", 1) for p in query.split("&") if p)
    if raw_body is None:
        raw_body = json.dumps(body) if body is not None else None
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": path,
        "rawQueryString": query,
        "queryStringParameters": params or None,
        "headers": hdrs,
        "requestContext": {
            "http": {
                "method": method,
                "path": path,
                "sourceIp": "203.0.113.7",
                "protocol": "HTTP/1.1",
                "userAgent": "pytest",
            },
            "stage": "$default",
            "requestId": "t",
            "accountId": "0",
            "apiId": "a",
            "domainName": "d",
            "time": "t",
            "timeEpoch": 0,
        },
        "body": raw_body,
        "isBase64Encoded": False,
    }


def call_full(
    method: str,
    path: str,
    body: Any = None,
    token: str | None = None,
    headers: dict[str, str] | None = None,
    raw_body: str | None = None,
) -> tuple[int, Any, dict[str, Any]]:
    resp = api.app.resolve(_event(method, path, body, token, headers, raw_body), None)  # type: ignore[arg-type]
    raw = resp.get("body") or ""
    ctype = (resp.get("headers") or {}).get("Content-Type", "")
    data = json.loads(raw) if raw and "json" in ctype else raw
    return resp["statusCode"], data, resp.get("headers") or {}


def call(method: str, path: str, body: Any = None, token: str | None = None) -> tuple[int, Any]:
    status, data, _ = call_full(method, path, body, token)
    return status, data


def signed_webhook(payload: dict[str, Any], secret: str = APP_SECRET) -> tuple[int, Any]:
    raw = json.dumps(payload)
    sig = "sha256=" + hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    status, data, _ = call_full(
        "POST", "/webhooks/whatsapp/fake", headers={"x-hub-signature-256": sig}, raw_body=raw
    )
    return status, data


# ---- Flow (Phase 2) crypto emulation + fake order-service client ----

_OAEP = padding.OAEP(
    mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None
)


def flow_keypair() -> tuple[bytes, bytes]:
    """``(private_pem, public_pem)`` for a fresh RSA-2048 key (private PKCS8, public SPKI)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


def encrypt_meta_request(
    public_pem: bytes,
    request: dict[str, Any],
    *,
    aes_key: bytes | None = None,
    iv: bytes | None = None,
) -> tuple[dict[str, Any], bytes, bytes]:
    """Emulate Meta: RSA-OAEP wrap a random AES key, AES-GCM encrypt the request JSON. Returns
    ``(body, aes_key, iv)`` where ``body`` is what Meta POSTs."""
    aes_key = aes_key or os.urandom(16)
    iv = iv or os.urandom(12)
    public_key = serialization.load_pem_public_key(public_pem)
    encrypted_aes_key = public_key.encrypt(aes_key, _OAEP)  # type: ignore[union-attr]
    ciphertext = AESGCM(aes_key).encrypt(iv, json.dumps(request).encode(), None)
    body = {
        "encrypted_flow_data": base64.b64encode(ciphertext).decode(),
        "encrypted_aes_key": base64.b64encode(encrypted_aes_key).decode(),
        "initial_vector": base64.b64encode(iv).decode(),
    }
    return body, aes_key, iv


def decrypt_meta_response(b64_response: str, aes_key: bytes, iv: bytes) -> dict[str, Any]:
    """What Meta's client does with our response: AES-GCM decrypt with the flipped IV."""
    flipped = bytes(b ^ 0xFF for b in iv)
    plaintext = AESGCM(aes_key).decrypt(flipped, base64.b64decode(b64_response), None)
    return json.loads(plaintext)  # type: ignore[no-any-return]


def signed_flow(raw_json: str, secret: str = APP_SECRET) -> tuple[int, Any, dict[str, Any]]:
    """POST a signed Flow endpoint request; returns ``(status, body, headers)`` (body is text)."""
    sig = "sha256=" + hmac.new(secret.encode(), raw_json.encode(), hashlib.sha256).hexdigest()
    return call_full(
        "POST", "/flows/order", headers={"x-hub-signature-256": sig}, raw_body=raw_json
    )


class FakeOnlineClient(OnlineClient):
    """In-memory order-service double; records calls so tests can assert on them."""

    def __init__(
        self,
        *,
        stores: list[dict[str, Any]] | None = None,
        menu: dict[str, Any] | None = None,
        quote: dict[str, Any] | None = None,
        order: dict[str, Any] | None = None,
        place_error: Exception | None = None,
        payment_proof: dict[str, Any] | None = None,
        payment_proof_error: Exception | None = None,
    ) -> None:
        self.stores = stores or []
        self.place_error = place_error
        self.payment_proof_error = payment_proof_error
        self._payment_proof = payment_proof or {
            "ref": "SGTVL-99-000012",
            "outlet_id": str(uuid4()),
            "store_name": "Spice Garden",
        }
        self._menu = menu or {
            "store": {"id": str(uuid4()), "name": "Spice Garden", "code": "SGTVL"},
            "channel_id": str(uuid4()),
            "items": [
                {
                    "id": str(uuid4()),
                    "name": "Masala Dosa",
                    "description": "Crisp",
                    "price": "80.00",
                }
            ],
        }
        self._quote = quote or {
            "lines": [
                {
                    "item_id": self._menu["items"][0]["id"],
                    "name": "Masala Dosa",
                    "qty": 2,
                    "line_total": "160.00",
                }
            ],
            "subtotal": "160.00",
            "promo_discount": "0.00",
            "total": "160.00",
        }
        self._order = order or {
            "ticket_id": str(uuid4()),
            "ref": "SGTVL-99-000012",
            "device_bill_no": "99-000012",
            "total": "160.00",
        }
        self.calls: list[tuple[str, Any]] = []

    def find_stores(self, code: str) -> list[dict[str, Any]]:
        self.calls.append(("find_stores", code))
        return [s for s in self.stores if s.get("code") == code]

    def order_link(self, tenant_id: str, outlet_id: str, phone: str) -> dict[str, Any]:
        self.calls.append(("order_link", (tenant_id, outlet_id, phone)))
        return {
            "token": "tok-" + outlet_id,
            "url": f"https://app.sgtvl.rest/order/?t=tok-{outlet_id}",
        }

    def get_menu(self, tenant_id: str, outlet_id: str) -> dict[str, Any]:
        self.calls.append(("get_menu", (tenant_id, outlet_id)))
        return self._menu

    def quote(self, tenant_id: str, outlet_id: str, lines: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(("quote", (tenant_id, outlet_id, lines)))
        return self._quote

    def place_order(
        self,
        tenant_id: str,
        outlet_id: str,
        *,
        idempotency_key: str,
        phone: str,
        name: str,
        pickup_at: str | None,
        note: str | None,
        lines: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "place_order",
                {
                    "tenant_id": tenant_id,
                    "outlet_id": outlet_id,
                    "idempotency_key": idempotency_key,
                    "phone": phone,
                    "name": name,
                    "pickup_at": pickup_at,
                    "note": note,
                    "lines": lines,
                },
            )
        )
        if self.place_error is not None:
            raise self.place_error
        return self._order

    def attach_payment_proof(
        self, phone: str, content_type: str, image_b64: str
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "attach_payment_proof",
                {"phone": phone, "content_type": content_type, "image_b64": image_b64},
            )
        )
        if self.payment_proof_error is not None:
            raise self.payment_proof_error
        return self._payment_proof


def meta_status(provider_msg_id: str, status: str, ts: int = 1_763_200_000) -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "statuses": [
                                {
                                    "id": provider_msg_id,
                                    "status": status,
                                    "timestamp": str(ts),
                                    "recipient_id": "919800000000",
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def meta_inbound(
    from_e164: str, body: str, msg_id: str | None = None, ts: int | None = None
) -> dict[str, Any]:
    """An inbound text webhook; ``ts`` (epoch seconds) defaults to now."""
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "messages": [
                                {
                                    "from": from_e164.lstrip("+"),
                                    "id": msg_id or f"wamid.in.{uuid4().hex}",
                                    "timestamp": str(ts if ts is not None else int(time.time())),
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def meta_inbound_image(
    from_e164: str,
    media_id: str,
    mime: str = "image/jpeg",
    msg_id: str | None = None,
    *,
    caption: str = "",
    ts: int | None = None,
) -> dict[str, Any]:
    """An inbound ``image`` message webhook (a UPI payment screenshot)."""
    image: dict[str, Any] = {"id": media_id, "mime_type": mime}
    if caption:
        image["caption"] = caption
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "messages": [
                                {
                                    "from": from_e164.lstrip("+"),
                                    "id": msg_id or f"wamid.img.{uuid4().hex}",
                                    "timestamp": str(ts if ts is not None else int(time.time())),
                                    "type": "image",
                                    "image": image,
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
