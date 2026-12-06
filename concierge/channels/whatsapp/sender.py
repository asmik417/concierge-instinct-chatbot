"""THE only way this app sends WhatsApp messages.

Every send goes through WhatsAppSender._send(), which:
  1. checks the allowlist (active contact with role "md")      -> else blocked_not_allowed
  2. checks the 24h customer-service window (non-template)     -> else blocked_window_closed
     or, for templates, that TEMPLATES_ENABLED is true         -> else blocked_templates_disabled
  3. posts to Meta via the client (which retries network/5xx/429)
  4. writes one wa_messages row, whatever the outcome

Blocked sends are logged and stored, never sent. Nothing raises to the caller:
you always get a SendResult back, so one failed message doesn't crash a digest.

Adding templates later (Phase 4) = implement send_template() + set
TEMPLATES_ENABLED=true. Nothing else in this file needs to change.
"""

from dataclasses import dataclass
from datetime import timedelta

from concierge.platform.config import Settings
from concierge.platform.db import WA_MESSAGES
from concierge.platform.logging_setup import current_request_id, log_event
from concierge.tenants.people import is_allowed
from concierge.platform.timeutil import Clock, as_utc
from concierge.channels.whatsapp.client import WINDOW_CLOSED_CODE, WhatsAppClient, WhatsAppError

# WhatsApp limits (characters)
TEXT_MAX = 4096
CTA_BODY_MAX = 1024
CTA_BUTTON_MAX = 20
CTA_HEADER_MAX = 60


@dataclass
class SendResult:
    ok: bool
    status: str  # "accepted" | "failed" | "blocked_not_allowed" | "blocked_window_closed" | "blocked_templates_disabled"
    wamid: str | None = None
    error: str | None = None


def _cut(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


class WhatsAppSender:
    def __init__(self, db, client: WhatsAppClient, settings: Settings, clock: Clock) -> None:
        self.db = db
        self.client = client
        self.settings = settings
        self.clock = clock

    # ---------- the window rule ----------

    def window_open(self, contact: dict) -> bool:
        """True if the MD messaged us less than 24h ago (minus a safety margin)."""
        last_inbound = contact.get("last_inbound_at")
        if last_inbound is None:
            return False
        margin = timedelta(minutes=self.settings.wa_window_margin_minutes)
        return self.clock() < as_utc(last_inbound) + timedelta(hours=24) - margin

    # ---------- public helpers ----------

    async def send_text(self, contact: dict, text: str, email_graph_id: str | None = None) -> SendResult:
        """email_graph_id: the email this message is about, if any (lets a quoted reply find it)."""
        text = _cut(text, TEXT_MAX)
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": contact.get("wa_id"),
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }
        record = {"text": text}
        if email_graph_id:
            record["email_graph_id"] = email_graph_id
        return await self._send(contact, "text", payload, record)

    async def send_buttons(self, contact: dict, body: str, buttons: list[tuple[str, str]],
                           email_graph_id: str | None = None) -> SendResult:
        """Interactive message with up to 3 quick-reply buttons [(id, title)]. A tap comes back as an
        inbound message whose text is the button's title. Body max 1024 characters, title max 20."""
        body = _cut(body, CTA_BODY_MAX)
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": contact.get("wa_id"),
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body},
                "action": {"buttons": [{"type": "reply", "reply": {"id": bid, "title": _cut(title, CTA_BUTTON_MAX)}}
                                       for bid, title in buttons[:3]]},
            },
        }
        record = {"text": body, "buttons": [title for _, title in buttons[:3]]}
        if email_graph_id:
            record["email_graph_id"] = email_graph_id
        return await self._send(contact, "interactive_buttons", payload, record)

    async def send_link_button(
        self,
        contact: dict,
        body: str,
        url: str,
        button_text: str = "Open in Outlook",
        header: str | None = None,
        email_graph_id: str | None = None,
    ) -> SendResult:
        """Interactive 'cta_url' message: text plus one button that opens a URL."""
        body = _cut(body, CTA_BODY_MAX)
        button_text = _cut(button_text, CTA_BUTTON_MAX)
        interactive = {
            "type": "cta_url",
            "body": {"text": body},
            "action": {"name": "cta_url", "parameters": {"display_text": button_text, "url": url}},
        }
        if header:
            interactive["header"] = {"type": "text", "text": _cut(header, CTA_HEADER_MAX)}
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": contact.get("wa_id"),
            "type": "interactive",
            "interactive": interactive,
        }
        record = {"text": body, "cta": {"display_text": button_text, "email_graph_id": email_graph_id}}
        return await self._send(contact, "interactive_cta", payload, record)

    async def send_template(self, contact: dict, name: str, language: str, params: list[str]) -> SendResult:
        """Phase 4: approved template messages (allowed outside the 24h window).

        TODO(Phase 4): build the real template payload (components/parameters/buttons)
        for the approved 'md_morning_digest' template. Until then TEMPLATES_ENABLED
        must stay false, and every call is blocked and logged.
        """
        payload = {
            "messaging_product": "whatsapp",
            "to": contact.get("wa_id"),
            "type": "template",
            "template": {
                "name": name,
                "language": {"code": language},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}],
            },
        }
        record = {"template": {"name": name, "language": language, "params": params}}
        return await self._send(contact, "template", payload, record)

    # ---------- status webhooks ----------

    async def apply_status(self, wamid: str, status: str, at, errors: list[dict]) -> None:
        """Update an outbound message with Meta's delivery status (sent/delivered/read/failed)."""
        rank = {"accepted": 0, "sent": 1, "delivered": 2, "read": 3}
        doc = await self.db[WA_MESSAGES].find_one({"wamid": wamid}, {"status": 1})
        if doc is None:
            log_event("wa_status_unknown_wamid", level="warning", wamid=wamid, status=status)
            return
        first_error = errors[0] if errors else {}
        entry = {"status": status, "at": at, "error_code": first_error.get("code"), "error_title": first_error.get("title")}
        update: dict = {"$push": {"status_history": entry}, "$set": {"updated_at": self.clock()}}
        current = doc.get("status", "accepted")
        # Statuses can arrive out of order; never move backwards (e.g. read -> delivered).
        if status == "failed" or rank.get(status, -1) > rank.get(current, -1):
            update["$set"]["status"] = status
        if status == "failed":
            update["$set"]["error"] = {"code": first_error.get("code"), "title": first_error.get("title"),
                                      "details": (first_error.get("error_data") or {}).get("details")}
            log_event("wa_delivery_failed", level="error", wamid=wamid, code=first_error.get("code"))
        await self.db[WA_MESSAGES].update_one({"wamid": wamid}, update)

    # ---------- the single gate ----------

    async def _send(self, contact: dict, kind: str, payload: dict, record: dict) -> SendResult:
        now = self.clock()
        base = {
            "direction": "out",
            "phone_number_id": self.settings.wa_phone_number_id,
            "wa_to": contact.get("wa_id") if contact else None,
            "contact_id": contact.get("_id") if contact else None,
            "allowed": is_allowed(contact),
            "request_id": current_request_id(),
            "kind": kind,
            "created_at": now,
            "updated_at": now,
            **record,
        }

        # 1. allowlist
        if not is_allowed(contact):
            return await self._store_blocked(base, "blocked_not_allowed")

        # 2. window (or template switch)
        if kind == "template":
            if not self.settings.templates_enabled:
                return await self._store_blocked(base, "blocked_templates_disabled")
        elif not self.window_open(contact):
            return await self._store_blocked(base, "blocked_window_closed")

        # 3. send
        try:
            wamid = await self.client.post_message(payload)
        except WhatsAppError as exc:
            status = "blocked_window_closed" if exc.code == WINDOW_CLOSED_CODE else "failed"
            base.update(status=status, status_history=[{"status": status, "at": now, "error_code": exc.code}],
                        error={"code": exc.code, "title": str(exc), "http_status": exc.http_status})
            await self.db[WA_MESSAGES].insert_one(base)
            log_event("wa_send_failed", level="error", kind=kind, code=exc.code, http_status=exc.http_status)
            return SendResult(ok=False, status=status, error=str(exc))

        # 4. record
        base.update(wamid=wamid, status="accepted", status_history=[{"status": "accepted", "at": now}])
        await self.db[WA_MESSAGES].insert_one(base)
        log_event("wa_sent", kind=kind, wamid=wamid)
        return SendResult(ok=True, status="accepted", wamid=wamid)

    async def _store_blocked(self, base: dict, status: str) -> SendResult:
        base.update(status=status, status_history=[{"status": status, "at": base["created_at"]}])
        await self.db[WA_MESSAGES].insert_one(base)
        log_event("wa_send_blocked", level="warning", reason=status, kind=base["kind"])
        return SendResult(ok=False, status=status)
