"""Client for order-service's WhatsApp storefront service routes (``/online/*``).

Those routes are protected by **API Gateway IAM auth**, so every request is SigV4-signed with the
Lambda role's credentials (service ``execute-api``). The base URL is order-service's HTTPS origin
(env ``SG_ORDER_ONLINE_URL``, e.g. ``https://orders.sgtvl.rest``); the CDK stack grants this
service's role ``execute-api:Invoke`` on order-service's ``OnlineExecuteApiArn``.

HTTP goes through stdlib ``urllib`` (same as the Meta adapter, keeps the Lambda bundle small). The
client is an ABC so tests inject a fake. A non-2xx response raises :class:`OnlineClientError`.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import urlencode


class OnlineClientError(Exception):
    """order-service was unreachable or returned a non-2xx response."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class OnlineClient(ABC):
    """The order-service storefront operations this service needs."""

    @abstractmethod
    def find_stores(self, code: str) -> list[dict[str, Any]]:
        """``GET /online/stores?code=`` -> ``[{tenant_id, outlet_id, store_name, code}]``."""

    @abstractmethod
    def order_link(self, tenant_id: str, outlet_id: str, phone: str) -> dict[str, Any]:
        """``POST /online/outlets/{outlet_id}/order-link`` -> ``{token, url}`` (link carries the
        store + this phone; the customer opens it to order without logging in)."""

    @abstractmethod
    def get_menu(self, tenant_id: str, outlet_id: str) -> dict[str, Any]:
        """``GET /online/outlets/{outlet_id}/menu?tenant_id=`` -> ``{store, channel_id, items}``."""

    @abstractmethod
    def quote(self, tenant_id: str, outlet_id: str, lines: list[dict[str, Any]]) -> dict[str, Any]:
        """``POST /online/outlets/{outlet_id}/quote`` -> ``{lines, subtotal, promo_discount,
        total}``."""

    @abstractmethod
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
        """``POST /online/outlets/{outlet_id}/orders`` -> ``{ticket_id, ref, device_bill_no,
        total}``. Idempotent on ``idempotency_key``."""

    @abstractmethod
    def attach_payment_proof(
        self, phone: str, content_type: str, image_b64: str
    ) -> dict[str, Any]:
        """``POST /online/payment-proof {phone, content_type, image_b64}`` -> ``{ref, outlet_id,
        store_name}`` for the sender's most recent PENDING WhatsApp order. Raises
        :class:`OnlineClientError` with ``status=404`` when the phone has no pending order."""


class SigV4OnlineClient(OnlineClient):
    def __init__(
        self,
        base_url: str,
        region: str,
        *,
        timeout: float = 10.0,
        session: Any | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._region = region
        self._timeout = timeout
        self._session = session

    def _credentials(self) -> Any:
        import boto3  # type: ignore[import-untyped]

        if self._session is None:
            self._session = boto3.Session()
        creds = self._session.get_credentials()
        if creds is None:
            raise OnlineClientError("no AWS credentials available for SigV4 signing")
        return creds.get_frozen_credentials()

    def _signed(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        from botocore.auth import SigV4Auth  # type: ignore[import-untyped]
        from botocore.awsrequest import AWSRequest  # type: ignore[import-untyped]

        url = f"{self._base}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        data = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        aws_request = AWSRequest(method=method, url=url, data=data, headers=headers)
        SigV4Auth(self._credentials(), "execute-api", self._region).add_auth(aws_request)
        req = urllib.request.Request(
            url, data=data, headers=dict(aws_request.headers), method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310
                status, raw = int(resp.status), bytes(resp.read())
        except urllib.error.HTTPError as exc:
            status, raw = int(exc.code), bytes(exc.read() or b"")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OnlineClientError(f"network error: {type(exc).__name__}") from exc
        if not 200 <= status < 300:
            detail = raw[:200].decode("utf-8", "replace")
            raise OnlineClientError(f"order-service HTTP {status}: {detail}", status=status)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise OnlineClientError("order-service returned non-JSON") from exc

    def find_stores(self, code: str) -> list[dict[str, Any]]:
        out = self._signed("GET", "/online/stores", params={"code": code})
        return list(out) if isinstance(out, list) else []

    def order_link(self, tenant_id: str, outlet_id: str, phone: str) -> dict[str, Any]:
        out: dict[str, Any] = self._signed(
            "POST",
            f"/online/outlets/{outlet_id}/order-link",
            body={"tenant_id": tenant_id, "phone": phone},
        )
        return out

    def get_menu(self, tenant_id: str, outlet_id: str) -> dict[str, Any]:
        out: dict[str, Any] = self._signed(
            "GET", f"/online/outlets/{outlet_id}/menu", params={"tenant_id": tenant_id}
        )
        return out

    def quote(self, tenant_id: str, outlet_id: str, lines: list[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = self._signed(
            "POST",
            f"/online/outlets/{outlet_id}/quote",
            body={"tenant_id": tenant_id, "lines": lines},
        )
        return out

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
        out: dict[str, Any] = self._signed(
            "POST",
            f"/online/outlets/{outlet_id}/orders",
            body={
                "tenant_id": tenant_id,
                "idempotency_key": idempotency_key,
                "phone": phone,
                "name": name,
                "pickup_at": pickup_at,
                "note": note,
                "lines": lines,
            },
        )
        return out

    def attach_payment_proof(
        self, phone: str, content_type: str, image_b64: str
    ) -> dict[str, Any]:
        out: dict[str, Any] = self._signed(
            "POST",
            "/online/payment-proof",
            body={"phone": phone, "content_type": content_type, "image_b64": image_b64},
        )
        return out
