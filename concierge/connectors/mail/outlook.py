"""Reading the MD's mailbox.

Everything else in the app talks to a `Mailbox` (the interface below):
  - GraphMailbox: the real one (Microsoft Graph, Inbox folder only)
  - FakeMailbox:  reads emails from a JSON fixture (tests + local demo)

EmailMeta.body_preview exists ONLY in memory, so the classifier can see it.
It is never stored in MongoDB and never logged (privacy rule 4).
"""

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

import httpx

from concierge.connectors.mail.outlook_auth import GraphAuthError, GraphTokenProvider
from concierge.platform.logging_setup import log_event
from concierge.platform.timeutil import Clock, as_utc

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
FETCH_MAX_BYTES = 5_000_000  # most one attachment response may be (JSON with the file as base64); beyond it we stop reading
SELECT_FIELDS = ",".join([
    "id", "internetMessageId", "conversationId", "subject", "from", "toRecipients",
    "receivedDateTime", "webLink", "hasAttachments", "importance", "isRead", "bodyPreview",
])


@dataclass
class EmailMeta:
    graph_id: str
    subject: str
    from_name: str
    from_address: str  # lowercase
    received_at: datetime  # aware UTC
    web_link: str
    internet_message_id: str = ""
    conversation_id: str = ""
    to_addresses: list[str] = field(default_factory=list)
    has_attachments: bool = False
    importance: str = "normal"
    is_read: bool = False
    body_preview: str = field(default="", repr=False)  # MEMORY ONLY - never store or log


@dataclass
class Person:
    name: str
    address: str  # lowercase

    def label(self) -> str:
        return f"{self.name} <{self.address}>" if self.name and self.name.lower() != self.address else self.address


@dataclass
class ReplyContext:
    """Who wrote an email and who else was on it: everything needed to address a reply."""
    graph_id: str
    subject: str
    sender: Person
    reply_to: list[Person] = field(default_factory=list)
    to: list[Person] = field(default_factory=list)
    cc: list[Person] = field(default_factory=list)


@dataclass
class Attachment:
    """A file on an email (never an inline picture). `content_b64` is filled only when the file is fetched to be sent."""
    attachment_id: str
    name: str
    content_type: str
    size: int
    content_b64: str = field(default="", repr=False)  # MEMORY ONLY - never store or log


def attachments_from_graph(items) -> list[Attachment]:
    out = []
    for a in items or []:
        if a.get("isInline") or a.get("@odata.type") != "#microsoft.graph.fileAttachment":
            continue  # signatures' pictures, and attached emails / cloud links, are not offered
            # (Graph returns @odata.type on every item, also with $select: checked live 7 Dec)
        out.append(Attachment(a["id"], a.get("name") or "attachment", a.get("contentType") or "application/octet-stream",
                              int(a.get("size") or 0), a.get("contentBytes") or ""))
    return out


def _people(items) -> list[Person]:
    out = []
    for r in items or []:
        ea = (r or {}).get("emailAddress") or {}
        address = (ea.get("address") or "").strip().lower()
        if address:
            out.append(Person(ea.get("name") or "", address))
    return out


def reply_context_from_graph(item: dict) -> ReplyContext:
    sender = _people([item.get("from")]) or [Person("", "")]
    return ReplyContext(graph_id=item["id"], subject=item.get("subject") or "", sender=sender[0],
                        reply_to=_people(item.get("replyTo")), to=_people(item.get("toRecipients")),
                        cc=_people(item.get("ccRecipients")))


def _recipients(people: list[Person]) -> list[dict]:
    return [{"emailAddress": {"address": p.address, **({"name": p.name} if p.name else {})}} for p in people]


class MailboxError(Exception):
    """The mailbox could not be read (auth, permissions, throttling that didn't clear, network).

    http_status is Graph's HTTP status when there was one (e.g. 403 = not allowed
    by the Exchange RBAC scope), else None (network problem)."""

    def __init__(self, message: str, http_status: int | None = None) -> None:
        super().__init__(message)
        self.http_status = http_status


class Mailbox(Protocol):
    async def list_messages(self, start: datetime, end: datetime, limit: int) -> list[EmailMeta]:
        """Inbox messages received in [start, end), newest first, at most `limit`."""
        ...

    async def get_message_body(self, graph_id: str) -> str:
        """Full text body of one email. Phase 2 (summarise) only; never stored."""
        ...

    async def get_reply_context(self, graph_id: str) -> ReplyContext:
        """Sender, Reply-To, To and Cc of one email (no body)."""
        ...

    async def send_reply(self, graph_id: str, html: str, to: list[Person], cc: list[Person]) -> None:
        """Send a reply to that email from the MD's mailbox, to exactly these recipients.
        The original is quoted below `html`. Raises MailboxError if Graph did not accept it."""
        ...

    async def send_new(self, subject: str, html: str, to: list[Person], cc: list[Person],
                       attachments: list[Attachment] | None = None) -> None:
        """Send a NEW email from the mailbox to exactly these recipients; a copy goes to Sent Items.
        Raises MailboxError if Graph did not accept it."""
        ...

    async def list_attachments(self, graph_id: str) -> list[Attachment]:
        """The files attached to one email: names, types and sizes, no content."""
        ...

    async def get_attachment(self, graph_id: str, attachment_id: str) -> Attachment:
        """One attached file WITH its content (base64), to be sent on. Never stored."""
        ...


def email_from_graph(item: dict) -> EmailMeta:
    """Convert one Graph message JSON object into EmailMeta."""
    sender = (item.get("from") or {}).get("emailAddress") or {}
    received = datetime.fromisoformat(item["receivedDateTime"].replace("Z", "+00:00"))
    return EmailMeta(
        graph_id=item["id"],
        subject=item.get("subject") or "",
        from_name=sender.get("name") or "",
        from_address=(sender.get("address") or "").lower(),
        received_at=as_utc(received),
        web_link=item.get("webLink") or "",
        internet_message_id=item.get("internetMessageId") or "",
        conversation_id=item.get("conversationId") or "",
        to_addresses=[((r.get("emailAddress") or {}).get("address") or "").lower()
                       for r in item.get("toRecipients") or []],
        has_attachments=bool(item.get("hasAttachments")),
        importance=item.get("importance") or "normal",
        is_read=bool(item.get("isRead")),
        body_preview=item.get("bodyPreview") or "",
    )


def _iso(dt: datetime) -> str:
    return as_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


class GraphMailbox:
    """Reads the MD's Inbox with app-only permissions (scoped to his mailbox by Exchange RBAC)."""

    def __init__(self, tokens: GraphTokenProvider, mailbox_address: str, timeout_seconds: float = 20.0) -> None:
        self.tokens = tokens
        self.mailbox = mailbox_address
        self.timeout = timeout_seconds

    async def _get(self, http: httpx.AsyncClient, url: str, params: dict | None = None,
                   headers: dict | None = None) -> dict:
        """GET with: one forced token refresh on 401, Retry-After on 429/503/504 (max 3 tries)."""
        refreshed = False
        for attempt in range(1, 4):
            try:
                token = await self.tokens.get_token(force_refresh=refreshed)
            except GraphAuthError as exc:
                raise MailboxError(f"Microsoft sign-in failed: {exc}") from exc
            try:
                resp = await http.get(url, params=params,
                                      headers={"Authorization": f"Bearer {token}", **(headers or {})})
            except httpx.HTTPError as exc:
                log_event("graph_network_error", level="warning", attempt=attempt, error=type(exc).__name__)
                if attempt == 3:
                    raise MailboxError("network error talking to Microsoft Graph") from exc
                await asyncio.sleep(2 * attempt)
                continue

            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 401 and not refreshed:
                log_event("graph_401_refreshing_token", level="warning")
                refreshed = True
                continue
            if resp.status_code in (429, 503, 504) and attempt < 3:
                wait = min(int(resp.headers.get("Retry-After", "5")), 30)
                log_event("graph_throttled", level="warning", status=resp.status_code, wait_s=wait)
                await asyncio.sleep(wait)
                continue
            if resp.status_code == 403:
                log_event("graph_access_denied", level="critical",
                          hint="Check the Exchange RBAC role assignment / scope for the MD mailbox")
            raise MailboxError(f"Graph returned HTTP {resp.status_code}", http_status=resp.status_code)
        raise MailboxError("Graph request failed after retries")

    async def list_messages(self, start: datetime, end: datetime, limit: int) -> list[EmailMeta]:
        url = f"{GRAPH_BASE}/users/{self.mailbox}/mailFolders/inbox/messages"
        params: dict | None = {
            "$select": SELECT_FIELDS,
            "$filter": f"receivedDateTime ge {_iso(start)} and receivedDateTime lt {_iso(end)}",
            "$orderby": "receivedDateTime desc",
            "$top": "50",
        }
        emails: list[EmailMeta] = []
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            while url and len(emails) < limit:
                data = await self._get(http, url, params)
                emails.extend(email_from_graph(item) for item in data.get("value", []))
                url = data.get("@odata.nextLink")  # already contains the query string
                params = None
        log_event("graph_list_done", count=min(len(emails), limit))
        return emails[:limit]

    async def get_message_body(self, graph_id: str) -> str:
        url = f"{GRAPH_BASE}/users/{self.mailbox}/messages/{graph_id}"
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            data = await self._get(http, url, {"$select": "body"},
                                   headers={"Prefer": 'outlook.body-content-type="text"'})
        return ((data.get("body") or {}).get("content")) or ""

    async def get_reply_context(self, graph_id: str) -> ReplyContext:
        url = f"{GRAPH_BASE}/users/{self.mailbox}/messages/{graph_id}"
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            data = await self._get(http, url, {"$select": "id,subject,from,replyTo,toRecipients,ccRecipients"})
        return reply_context_from_graph(data)

    async def send_reply(self, graph_id: str, html: str, to: list[Person], cc: list[Person]) -> None:
        """POST /messages/{id}/reply with an explicit recipient list, so what the MD confirmed is what goes out.
        Needs the Mail.Send application permission. Graph answers 202 and saves a copy in Sent Items.

        Sending is NOT retried on network errors or 5xx: Graph may have accepted the mail already,
        and a second attempt could send it twice. Only 401 (token refresh) and 429 (not accepted) retry."""
        url = f"{GRAPH_BASE}/users/{self.mailbox}/messages/{graph_id}/reply"
        payload = {"comment": html, "message": {"toRecipients": _recipients(to), "ccRecipients": _recipients(cc)}}
        await self._post_send(url, payload)
        log_event("graph_reply_sent", to=len(to), cc=len(cc))

    async def send_new(self, subject: str, html: str, to: list[Person], cc: list[Person],
                       attachments: list[Attachment] | None = None) -> None:
        """POST /sendMail: a new email to exactly the confirmed recipients, saved in Sent Items.
        Same permission (Mail.Send) and the same no-retry rule as send_reply. Attachments travel inside
        the request, so together they must stay under Graph's 4 MB request limit (drafts.py caps them)."""
        url = f"{GRAPH_BASE}/users/{self.mailbox}/sendMail"
        message = {"subject": subject, "body": {"contentType": "HTML", "content": html},
                   "toRecipients": _recipients(to), "ccRecipients": _recipients(cc)}
        if attachments:
            message["attachments"] = [{"@odata.type": "#microsoft.graph.fileAttachment", "name": a.name,
                                       "contentType": a.content_type, "contentBytes": a.content_b64} for a in attachments]
        await self._post_send(url, {"message": message, "saveToSentItems": True})
        log_event("graph_new_sent", to=len(to), cc=len(cc), attachments=len(attachments or []))

    async def list_attachments(self, graph_id: str) -> list[Attachment]:
        url = f"{GRAPH_BASE}/users/{self.mailbox}/messages/{graph_id}/attachments"
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            data = await self._get(http, url, {"$select": "id,name,contentType,size,isInline"})
        return attachments_from_graph(data.get("value"))

    async def get_attachment(self, graph_id: str, attachment_id: str) -> Attachment:
        """Read as a stream and stop at FETCH_MAX_BYTES: the size Graph reported is not trusted to
        decide how much this process loads into memory."""
        url = f"{GRAPH_BASE}/users/{self.mailbox}/messages/{graph_id}/attachments/{attachment_id}"
        raw = b""
        async with httpx.AsyncClient(timeout=max(self.timeout, 60.0)) as http:
            for refreshed in (False, True):
                try:
                    token = await self.tokens.get_token(force_refresh=refreshed)
                except GraphAuthError as exc:
                    raise MailboxError(f"Microsoft sign-in failed: {exc}") from exc
                try:
                    async with http.stream("GET", url, headers={"Authorization": f"Bearer {token}"}) as resp:
                        if resp.status_code == 401 and not refreshed:
                            continue
                        if resp.status_code != 200:
                            raise MailboxError(f"Graph returned HTTP {resp.status_code} for the attachment",
                                               http_status=resp.status_code)
                        chunks, total = [], 0
                        async for chunk in resp.aiter_bytes():
                            total += len(chunk)
                            if total > FETCH_MAX_BYTES:
                                raise MailboxError("the attachment is larger than this service will load")
                            chunks.append(chunk)
                        raw = b"".join(chunks)
                        break
                except httpx.HTTPError as exc:
                    raise MailboxError("network error reading the attachment") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise MailboxError("the attachment could not be read") from exc
        found = attachments_from_graph([data])
        if not found or not found[0].content_b64:
            raise MailboxError("that attachment has no file content")
        return found[0]

    async def _post_send(self, url: str, payload: dict) -> None:
        refreshed = False
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            for attempt in range(1, 4):
                try:
                    token = await self.tokens.get_token(force_refresh=refreshed)
                except GraphAuthError as exc:
                    raise MailboxError(f"Microsoft sign-in failed: {exc}") from exc
                try:
                    resp = await http.post(url, json=payload, headers={"Authorization": f"Bearer {token}"})
                except httpx.HTTPError as exc:
                    log_event("graph_send_network_error", level="error", error=type(exc).__name__)
                    raise MailboxError("network error while sending; it may or may not have gone out") from exc
                if resp.status_code in (200, 202):
                    return
                if resp.status_code == 401 and not refreshed:
                    refreshed = True
                    continue
                if resp.status_code == 429 and attempt < 3:
                    wait = min(int(resp.headers.get("Retry-After", "5")), 30)
                    log_event("graph_throttled", level="warning", status=429, wait_s=wait)
                    await asyncio.sleep(wait)
                    continue
                if resp.status_code == 403:
                    log_event("graph_send_denied", level="critical", hint="The app needs the Mail.Send permission")
                raise MailboxError(f"Graph returned HTTP {resp.status_code} for the send", http_status=resp.status_code)
        raise MailboxError("Graph did not accept the email after retries")


class FakeMailbox:
    """Emails from a JSON fixture. Each item is Graph-shaped, but instead of
    receivedDateTime it has "received_minutes_ago" (relative to the clock),
    so the fixture works on any date."""

    def __init__(self, fixture_path: str | Path, clock: Clock) -> None:
        self.items: list[dict] = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
        self.clock = clock
        self.calls: list[tuple] = []  # what was asked of the mailbox (tests check this)
        self.fail_next: MailboxError | None = None
        self.sent_replies: list[dict] = []  # what send_reply was asked to send
        self.sent_new: list[dict] = []  # what send_new was asked to send
        self.fail_send: MailboxError | None = None

    def _all(self) -> list[EmailMeta]:
        now = self.clock()
        emails = []
        for item in self.items:
            received = now - timedelta(minutes=item["received_minutes_ago"])
            graph_item = {k: v for k, v in item.items() if k != "received_minutes_ago"}
            graph_item["receivedDateTime"] = _iso(received)
            emails.append(email_from_graph(graph_item))
        return sorted(emails, key=lambda e: e.received_at, reverse=True)

    async def list_messages(self, start: datetime, end: datetime, limit: int) -> list[EmailMeta]:
        self.calls.append(("list_messages", start, end, limit))
        if self.fail_next is not None:
            err, self.fail_next = self.fail_next, None
            raise err
        return [e for e in self._all() if as_utc(start) <= e.received_at < as_utc(end)][:limit]

    async def get_message_body(self, graph_id: str) -> str:
        self.calls.append(("get_message_body", graph_id))
        for item in self.items:
            if item["id"] == graph_id:
                return item.get("body_text", item.get("bodyPreview", ""))
        raise MailboxError("not found")

    async def get_reply_context(self, graph_id: str) -> ReplyContext:
        self.calls.append(("get_reply_context", graph_id))
        for item in self.items:
            if item["id"] == graph_id:
                return reply_context_from_graph(item)
        raise MailboxError("not found", http_status=404)

    async def send_reply(self, graph_id: str, html: str, to: list[Person], cc: list[Person]) -> None:
        self.calls.append(("send_reply", graph_id))
        if self.fail_send is not None:
            err, self.fail_send = self.fail_send, None
            raise err
        self.sent_replies.append({"graph_id": graph_id, "html": html, "to": [p.address for p in to],
                                  "cc": [p.address for p in cc]})

    async def send_new(self, subject: str, html: str, to: list[Person], cc: list[Person],
                       attachments: list[Attachment] | None = None) -> None:
        self.calls.append(("send_new", subject))
        if self.fail_send is not None:
            err, self.fail_send = self.fail_send, None
            raise err
        sent = {"subject": subject, "html": html, "to": [p.address for p in to], "cc": [p.address for p in cc]}
        if attachments:
            sent["attachments"] = [(a.name, a.content_b64) for a in attachments]
        self.sent_new.append(sent)

    def _item(self, graph_id: str) -> dict:
        for item in self.items:
            if item["id"] == graph_id:
                return item
        raise MailboxError("not found", http_status=404)

    async def list_attachments(self, graph_id: str) -> list[Attachment]:
        self.calls.append(("list_attachments", graph_id))
        return [Attachment(a.attachment_id, a.name, a.content_type, a.size)
                for a in attachments_from_graph(self._item(graph_id).get("attachments"))]

    async def get_attachment(self, graph_id: str, attachment_id: str) -> Attachment:
        self.calls.append(("get_attachment", graph_id, attachment_id))
        for a in attachments_from_graph(self._item(graph_id).get("attachments")):
            if a.attachment_id == attachment_id:
                return a
        raise MailboxError("not found", http_status=404)
