"""In-memory provider for tests and local dev: records every send, never touches the network.

Webhook verification and parsing reuse the Meta format (same signature header and body shape), so
route tests can sign payloads with the configured ``app_secret``. ``fail_next`` scripts errors:
push a :class:`ProviderError` and the next send raises it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .base import Button, ProviderError
from .meta_cloud import MetaCloudProvider


@dataclass
class SentRecord:
    to: str
    kind: str  # "template" | "text" | "flow"
    template_name: str | None = None
    language: str | None = None
    params: list[str] | dict[str, str] = field(default_factory=list)
    buttons: list[Button] = field(default_factory=list)
    text: str | None = None
    provider_msg_id: str = ""
    flow_id: str | None = None
    flow_token: str | None = None
    cta: str | None = None
    screen: str | None = None
    header: str | None = None
    body: str | None = None


class FakeProvider(MetaCloudProvider):
    name = "fake"

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config or {}, transport=self._no_network)
        self.sent: list[SentRecord] = []
        self.fail_next: list[ProviderError] = []
        # Canned media returned by ``download_media``; ``downloaded`` records the ids requested and
        # ``fail_download`` scripts errors (push a ProviderError and the next download raises it).
        self.media_content_type = "image/jpeg"
        self.media_bytes = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
        self.downloaded: list[str] = []
        self.fail_download: list[ProviderError] = []

    @staticmethod
    def _no_network(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
        raise AssertionError("FakeProvider never calls the network")

    def download_media(self, media_id: str) -> tuple[str, bytes]:
        self.downloaded.append(media_id)
        if self.fail_download:
            raise self.fail_download.pop(0)
        return self.media_content_type, self.media_bytes

    def _next_id(self) -> str:
        if self.fail_next:
            raise self.fail_next.pop(0)
        return f"wamid.fake.{uuid4().hex}"

    def send_template(
        self,
        to_e164: str,
        template_name: str,
        language: str,
        params: list[str] | dict[str, str],
        buttons: list[Button],
    ) -> str:
        msg_id = self._next_id()
        self.sent.append(
            SentRecord(to_e164, "template", template_name, language, params, buttons,
                       provider_msg_id=msg_id)
        )  # fmt: skip
        return msg_id

    def send_text(self, to_e164: str, text: str) -> str:
        msg_id = self._next_id()
        self.sent.append(SentRecord(to_e164, "text", text=text, provider_msg_id=msg_id))
        return msg_id

    def send_flow(
        self,
        to_e164: str,
        flow_id: str,
        flow_token: str,
        *,
        cta: str,
        screen: str,
        header: str | None = None,
        body: str | None = None,
    ) -> str:
        msg_id = self._next_id()
        self.sent.append(
            SentRecord(
                to_e164,
                "flow",
                provider_msg_id=msg_id,
                flow_id=flow_id,
                flow_token=flow_token,
                cta=cta,
                screen=screen,
                header=header,
                body=body,
            )
        )
        return msg_id
