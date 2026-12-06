"""Low-level HTTP client for the WhatsApp Cloud API.

Only sender.py should use this. It knows HOW to post a message to Meta;
it does not decide WHETHER a message may be sent (that is sender.py's job).

Three implementations share the same method:
  - WhatsAppCloudClient: the real one (httpx -> graph.facebook.com), for the MD's number
  - BridgeWhatsAppClient: hands the message to the front-desk bot, which owns the employee number
  - FakeWhatsAppClient:  records payloads in memory (tests + local demo)
"""

import asyncio
import random
from dataclasses import dataclass
from typing import Protocol

import httpx

from concierge.platform.config import Settings
from concierge.platform.logging_setup import log_event


class WhatsAppError(Exception):
    """A send that Meta rejected or that never reached Meta."""

    def __init__(self, message: str, code: int | None = None, http_status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.code = code  # Meta error code, e.g. 131047 = 24h window closed
        self.http_status = http_status
        self.retryable = retryable


# Meta error code meaning "more than 24 hours since the customer last replied".
WINDOW_CLOSED_CODE = 131047


class WhatsAppClient(Protocol):
    async def post_message(self, payload: dict) -> str:
        """Send one message payload. Returns Meta's message id (wamid) or raises WhatsAppError."""
        ...


@dataclass
class WhatsAppCloudClient:
    settings: Settings
    max_attempts: int = 3
    timeout_seconds: float = 15.0

    @property
    def url(self) -> str:
        s = self.settings
        return f"https://graph.facebook.com/{s.wa_graph_version}/{s.wa_phone_number_id}/messages"

    async def post_message(self, payload: dict) -> str:
        headers = {"Authorization": f"Bearer {self.settings.wa_access_token.get_secret_value()}"}
        last_error: WhatsAppError | None = None

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as http:
            for attempt in range(1, self.max_attempts + 1):
                try:
                    resp = await http.post(self.url, json=payload, headers=headers)
                except httpx.HTTPError as exc:  # network problem, timeout, DNS...
                    last_error = WhatsAppError(f"network error: {type(exc).__name__}", retryable=True)
                else:
                    if resp.status_code < 300:
                        data = resp.json()
                        return data["messages"][0]["id"]
                    last_error = _error_from_response(resp)

                if not last_error.retryable or attempt == self.max_attempts:
                    break
                wait = (2 ** (attempt - 1)) + random.random()  # 1s, 2s (+ jitter)
                log_event("wa_send_retry", level="warning", attempt=attempt, wait_s=round(wait, 1),
                          code=last_error.code, http_status=last_error.http_status)
                await asyncio.sleep(wait)

        assert last_error is not None
        raise last_error


def _error_from_response(resp: httpx.Response) -> WhatsAppError:
    try:
        err = resp.json().get("error", {})
    except ValueError:
        err = {}
    code = err.get("code")
    message = err.get("message") or f"HTTP {resp.status_code}"
    retryable = resp.status_code >= 500 or resp.status_code == 429
    return WhatsAppError(message, code=code, http_status=resp.status_code, retryable=retryable)


@dataclass
class BridgeWhatsAppClient:
    """Sends on the employee number by handing the message to the front-desk bot, which owns that number.

    We post the same payload we would give Meta to BRIDGE_SEND_URL on this machine; the front-desk bot sends
    it with its own token, records it in its own history, and answers {"wamid": "..."}. So there is
    one sender per number and we never hold the front-desk bot's WhatsApp token.
    The URL must be a loopback address: a typo must not send messages and the secret somewhere else."""
    settings: Settings
    timeout_seconds: float = 15.0
    transport: object = None  # tests pass an httpx.MockTransport

    def _url(self) -> str:
        url = self.settings.bridge_send_url
        secret = self.settings.internal_api_secret.get_secret_value()
        host = url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
        if not url.startswith("http://") or host not in {"127.0.0.1", "localhost"} or len(secret) < 32:
            raise WhatsAppError("the bridge to the front-desk bot is not configured (BRIDGE_SEND_URL / INTERNAL_API_SECRET)")
        return url

    async def post_message(self, payload: dict) -> str:
        url = self._url()
        headers = {"X-Concierge-Secret": self.settings.internal_api_secret.get_secret_value()}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, transport=self.transport) as http:
                resp = await http.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            log_event("bridge_send_network_error", level="warning", error=type(exc).__name__)
            raise WhatsAppError("the front-desk bot did not answer", retryable=True) from exc
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code == 200 and isinstance(data, dict) and data.get("wamid"):
            return str(data["wamid"])
        code = data.get("code") if isinstance(data, dict) else None  # Meta's error code, passed through by the front-desk bot
        raise WhatsAppError(f"the front-desk bot refused the message (HTTP {resp.status_code})",
                            code=code if isinstance(code, int) else None, http_status=resp.status_code)


class FakeWhatsAppClient:
    """Pretends to be Meta. Keeps every payload so tests can inspect what was 'sent'."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.fail_next: WhatsAppError | None = None  # set this to simulate one failure
        self._counter = 0

    async def post_message(self, payload: dict) -> str:
        if self.fail_next is not None:
            err, self.fail_next = self.fail_next, None
            raise err
        self._counter += 1
        self.sent.append(payload)
        return f"wamid.FAKE{self._counter:04d}"
