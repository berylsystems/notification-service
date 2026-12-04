"""Meta WhatsApp Flow endpoint encryption (the "encrypted data exchange").

Meta encrypts every request to a Flow data endpoint and expects the response encrypted with the
same AES key:

* **Request** body is ``{"encrypted_flow_data", "encrypted_aes_key", "initial_vector"}`` (all
  base64). The AES key is RSA-OAEP(SHA-256, MGF1 SHA-256) wrapped with *our* public key (uploaded
  to Meta as the business public key); we unwrap it with the matching private key. The flow data is
  AES-GCM with that key, nonce = ``initial_vector``, no AAD; the bytes are ``ciphertext || 16-byte
  tag``.
* **Response** is AES-GCM with the *same* key but a **flipped IV** (bitwise NOT of every byte of
  the request IV), base64 of ``ciphertext || tag``, returned as a plain ``text/plain`` body.

AES-128/192/256 are all accepted (Meta uses 128): :class:`AESGCM` picks the mode from the key
length. See https://developers.facebook.com/docs/whatsapp/flows/reference/implementingyourflowendpoint
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class FlowCryptoError(Exception):
    """The request could not be decrypted (bad key, bad padding, or malformed body)."""


_OAEP = padding.OAEP(
    mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None
)


def decrypt_request(
    private_key_pem: bytes, body: dict[str, Any]
) -> tuple[dict[str, Any], bytes, bytes]:
    """Decrypt a Flow endpoint request. Returns ``(plaintext_dict, aes_key, iv)`` — the AES key and
    IV are returned so the caller can encrypt the response with the same key (and flipped IV)."""
    try:
        encrypted_flow_data = base64.b64decode(body["encrypted_flow_data"])
        encrypted_aes_key = base64.b64decode(body["encrypted_aes_key"])
        iv = base64.b64decode(body["initial_vector"])
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise FlowCryptoError("malformed encrypted request body") from exc
    try:
        private_key = serialization.load_pem_private_key(private_key_pem, password=None)
        aes_key = private_key.decrypt(encrypted_aes_key, _OAEP)  # type: ignore[union-attr]
    except (ValueError, TypeError) as exc:
        raise FlowCryptoError("could not unwrap the AES key") from exc
    try:
        plaintext = AESGCM(aes_key).decrypt(iv, encrypted_flow_data, None)
    except Exception as exc:  # cryptography raises InvalidTag / ValueError
        raise FlowCryptoError("could not decrypt the flow data") from exc
    try:
        parsed: dict[str, Any] = json.loads(plaintext)
    except ValueError as exc:
        raise FlowCryptoError("decrypted flow data is not JSON") from exc
    return parsed, aes_key, iv


def encrypt_response(response: dict[str, Any], aes_key: bytes, iv: bytes) -> str:
    """AES-GCM encrypt ``response`` with ``aes_key`` and the flipped request IV; return base64 of
    ``ciphertext || tag`` (what Meta expects as a ``text/plain`` body)."""
    flipped_iv = bytes(b ^ 0xFF for b in iv)
    plaintext = json.dumps(response, separators=(",", ":")).encode()
    ciphertext = AESGCM(aes_key).encrypt(flipped_iv, plaintext, None)
    return base64.b64encode(ciphertext).decode("ascii")
