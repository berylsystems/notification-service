"""Flow (Phase 2) units: crypto round-trip, flow_token, and the /flows/order endpoint.

None of these touch the DB — the Flow endpoint has no DB dependency — so they run without Docker.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from helpers import (
    FakeOnlineClient,
    decrypt_meta_response,
    encrypt_meta_request,
    flow_keypair,
    provider_config,
    signed_flow,
)
from notification_service import config
from notification_service.api import deps
from notification_service.providers.fake import FakeProvider
from notification_service.services import flow_crypto, flow_token, flows
from notification_service.services.online_client import OnlineClientError

# ---- flow_crypto round-trip (incl. flipped IV) ----


def test_flow_crypto_roundtrip_and_flipped_iv() -> None:
    private_pem, public_pem = flow_keypair()
    request = {"version": "3.0", "action": "INIT", "flow_token": "tok", "data": {"x": 1}}
    body, aes_key, iv = encrypt_meta_request(public_pem, request)

    parsed, key_out, iv_out = flow_crypto.decrypt_request(private_pem, body)
    assert parsed == request
    assert key_out == aes_key and iv_out == iv

    response = {"screen": "MENU", "data": {"items": []}}
    b64 = flow_crypto.encrypt_response(response, key_out, iv_out)
    # The client (Meta) must be able to read it back with the flipped IV.
    assert decrypt_meta_response(b64, aes_key, iv) == response


@pytest.mark.parametrize("key_len", [16, 24, 32])
def test_flow_crypto_supports_128_192_256(key_len: int) -> None:
    private_pem, public_pem = flow_keypair()
    body, aes_key, iv = encrypt_meta_request(
        public_pem, {"action": "ping"}, aes_key=os.urandom(key_len)
    )
    parsed, key_out, iv_out = flow_crypto.decrypt_request(private_pem, body)
    assert parsed == {"action": "ping"} and len(key_out) == key_len


def test_flow_crypto_bad_body_raises() -> None:
    private_pem, _ = flow_keypair()
    with pytest.raises(flow_crypto.FlowCryptoError):
        flow_crypto.decrypt_request(private_pem, {"encrypted_flow_data": "!!", "x": 1})


# ---- flow_token make / verify / tamper / expiry ----


def test_flow_token_roundtrip() -> None:
    secret = b"a-secret"
    tenant, outlet, phone = str(uuid4()), str(uuid4()), "+919597293778"
    token = flow_token.make(secret, tenant, outlet, phone)
    claims = flow_token.verify(secret, token)
    assert claims == {"tenant_id": tenant, "outlet_id": outlet, "phone": phone}


def test_flow_token_tamper_and_wrong_secret() -> None:
    secret = b"a-secret"
    token = flow_token.make(secret, str(uuid4()), str(uuid4()), "+919597293778")
    assert flow_token.verify(b"other-secret", token) is None
    payload, sig = token.split(".")
    assert flow_token.verify(secret, f"{payload}.{sig[:-2]}XY") is None  # tampered signature
    assert flow_token.verify(secret, "garbage") is None
    assert flow_token.verify(secret, "a.b.c") is None


def test_flow_token_expiry() -> None:
    secret = b"a-secret"
    long_ago = datetime.now(UTC) - timedelta(hours=2)
    token = flow_token.make(
        secret, str(uuid4()), str(uuid4()), "+91999", ttl=timedelta(minutes=30), now=long_ago
    )
    assert flow_token.verify(secret, token) is None  # expired
    fresh = flow_token.make(secret, "t", "o", "+91999", ttl=timedelta(hours=1))
    assert flow_token.verify(secret, fresh) is not None


# ---- endpoint ----


@pytest.fixture
def flow_env() -> Iterator[tuple[bytes, FakeOnlineClient]]:
    """Configure deps for the Flow endpoint (no engine needed)."""
    private_pem, public_pem = flow_keypair()
    client = FakeOnlineClient()
    deps.configure(
        provider=FakeProvider(provider_config()),
        online_client=client,
        flow_private_key=private_pem,
    )
    yield public_pem, client
    deps.reset()


def _token(outlet_id: str, phone: str = "+919597293778", tenant_id: str | None = None) -> str:
    return flow_token.make(config.app_secret_bytes(), tenant_id or str(uuid4()), outlet_id, phone)


def _post(public_pem: bytes, request: dict[str, Any]) -> tuple[dict[str, Any], bytes, bytes]:
    body, aes_key, iv = encrypt_meta_request(public_pem, request)
    status, text_body, _ = signed_flow(json.dumps(body))
    assert status == 200, text_body
    return decrypt_meta_response(text_body, aes_key, iv), aes_key, iv


def test_endpoint_ping_active(flow_env: tuple[bytes, FakeOnlineClient]) -> None:
    public_pem, _ = flow_env
    resp, _, _ = _post(public_pem, {"version": "3.0", "action": "ping"})
    assert resp == {"data": {"status": "active"}}


def test_endpoint_error_message_acknowledged(flow_env: tuple[bytes, FakeOnlineClient]) -> None:
    public_pem, _ = flow_env
    resp, _, _ = _post(
        public_pem,
        {"version": "3.0", "action": "data_exchange", "data": {"error_message": "boom"}},
    )
    assert resp == {"data": {"acknowledged": True}}


def test_endpoint_init_returns_menu(flow_env: tuple[bytes, FakeOnlineClient]) -> None:
    public_pem, client = flow_env
    outlet = str(uuid4())
    resp, _, _ = _post(
        public_pem, {"version": "3.0", "action": "INIT", "flow_token": _token(outlet)}
    )
    assert resp["screen"] == "MENU"
    assert resp["data"]["store_name"] == "Spice Garden"
    assert resp["data"]["items"][0]["title"] == "Masala Dosa"
    assert ("get_menu", (client.calls[0][1])) == client.calls[0]


def test_endpoint_invalid_token_is_terminal_not_500(
    flow_env: tuple[bytes, FakeOnlineClient],
) -> None:
    public_pem, _ = flow_env
    resp, _, _ = _post(
        public_pem, {"version": "3.0", "action": "INIT", "flow_token": "not-a-valid-token"}
    )
    assert resp["screen"] == "SUCCESS"
    assert "error_message" in resp["data"]["extension_message_response"]["params"]


def test_endpoint_menu_to_review_quotes(flow_env: tuple[bytes, FakeOnlineClient]) -> None:
    public_pem, client = flow_env
    outlet, item = str(uuid4()), str(uuid4())
    token = _token(outlet)
    resp, _, _ = _post(
        public_pem,
        {
            "version": "3.0",
            "action": "data_exchange",
            "screen": "MENU",
            "flow_token": token,
            "data": {"lines": [{"item_id": item, "qty": 2}]},
        },
    )
    assert resp["screen"] == "REVIEW"
    assert resp["data"]["total_label"] == "₹160.00"
    quote_call = next(c for c in client.calls if c[0] == "quote")
    assert quote_call[1][2] == [{"item_id": item, "qty": 2}]


def test_endpoint_review_place_order_success(flow_env: tuple[bytes, FakeOnlineClient]) -> None:
    public_pem, client = flow_env
    outlet, item = str(uuid4()), str(uuid4())
    phone = "+919812345678"
    token = _token(outlet, phone=phone)
    resp, _, _ = _post(
        public_pem,
        {
            "version": "3.0",
            "action": "data_exchange",
            "screen": "REVIEW",
            "flow_token": token,
            "data": {"name": "Ravi", "note": "no onions", "lines": [{"item_id": item, "qty": 2}]},
        },
    )
    assert resp["screen"] == "SUCCESS"
    params = resp["data"]["extension_message_response"]["params"]
    assert params["flow_token"] == token and params["ref"] == "SGTVL-99-000012"
    place = next(c for c in client.calls if c[0] == "place_order")[1]
    assert place["idempotency_key"] == token  # flow_token is the idempotency key
    assert place["phone"] == phone  # phone comes from the token, not the form
    assert place["name"] == "Ravi" and place["note"] == "no onions"
    assert place["lines"] == [{"item_id": item, "qty": 2}]


def test_process_flow_ordering_closed_is_terminal() -> None:
    outlet = str(uuid4())
    token = _token(outlet)
    client = FakeOnlineClient(
        place_error=OnlineClientError("order-service HTTP 409: ordering-closed", status=409)
    )
    resp = flows.process_flow(
        request={
            "action": "data_exchange",
            "screen": "REVIEW",
            "flow_token": token,
            "data": {"lines": [{"item_id": str(uuid4()), "qty": 1}]},
        },
        online_client=client,
        app_secret=config.app_secret_bytes(),
    )
    assert resp["screen"] == "SUCCESS"
    msg = resp["data"]["extension_message_response"]["params"]["error_message"]
    assert "closed" in msg.lower()


def test_endpoint_bad_signature_rejected(flow_env: tuple[bytes, FakeOnlineClient]) -> None:
    public_pem, _ = flow_env
    body, _, _ = encrypt_meta_request(public_pem, {"action": "ping"})
    status, _, _ = signed_flow(json.dumps(body), secret="wrong-secret")
    assert status == 401


def test_endpoint_undecryptable_returns_421(flow_env: tuple[bytes, FakeOnlineClient]) -> None:
    # Correctly signed, but encrypted with a key we don't hold -> 421 (Meta re-fetches the key).
    _, other_public = flow_keypair()
    body, _, _ = encrypt_meta_request(other_public, {"action": "ping"})
    status, _, _ = signed_flow(json.dumps(body))
    assert status == 421
