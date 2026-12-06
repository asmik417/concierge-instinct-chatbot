"""Turns Meta's nested webhook JSON into simple objects.

A WhatsApp webhook body looks like:

    {"object": "whatsapp_business_account",
     "entry": [{"id": "<WABA_ID>",
                "changes": [{"field": "messages",
                             "value": {"metadata": {"phone_number_id": "...", "display_phone_number": "..."},
                                       "contacts": [...],
                                       "messages": [...],     # inbound messages
                                       "statuses": [...]}}]}]}   # delivery receipts for OUR messages

One body can hold several entries/changes/messages, so we return a list.
Each item keeps its phone_number_id, so the webhook can drop anything that
isn't for this bot's own number.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class InboundMessage:
    phone_number_id: str
    wamid: str
    wa_from: str  # sender's WhatsApp id (number without '+')
    timestamp: datetime
    kind: str  # "text" | "button" | "interactive" | "other"
    text: str  # message text, or the tapped button's title; "" for media etc.
    raw_type: str  # Meta's own type field, e.g. "text", "image"
    context_wamid: str | None = None  # set when the MD replied to (quoted) one of our messages


@dataclass
class StatusUpdate:
    phone_number_id: str
    wamid: str
    status: str  # "sent" | "delivered" | "read" | "failed"
    timestamp: datetime
    recipient_id: str
    errors: list[dict] = field(default_factory=list)


def _ts(value) -> datetime:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def _message_text(msg: dict) -> tuple[str, str]:
    """Return (kind, text) for one inbound message."""
    msg_type = msg.get("type", "")
    if msg_type == "text":
        return "text", (msg.get("text") or {}).get("body", "")
    if msg_type == "button":  # quick-reply button on a template (Phase 4)
        return "button", (msg.get("button") or {}).get("text", "")
    if msg_type == "interactive":
        inter = msg.get("interactive") or {}
        reply = inter.get("button_reply") or inter.get("list_reply") or {}
        return "interactive", reply.get("title", "")
    return "other", ""


def parse_webhook(body: dict) -> list[InboundMessage | StatusUpdate]:
    """Extract all inbound messages and status updates from one webhook body."""
    items: list[InboundMessage | StatusUpdate] = []
    if not isinstance(body, dict):
        return items

    for entry in body.get("entry") or []:
        for change in entry.get("changes") or []:
            if change.get("field") != "messages":
                continue
            value = change.get("value") or {}
            phone_number_id = str((value.get("metadata") or {}).get("phone_number_id", ""))

            for msg in value.get("messages") or []:
                kind, text = _message_text(msg)
                items.append(
                    InboundMessage(
                        phone_number_id=phone_number_id,
                        wamid=str(msg.get("id", "")),
                        wa_from=str(msg.get("from", "")),
                        timestamp=_ts(msg.get("timestamp")),
                        kind=kind,
                        text=text,
                        raw_type=str(msg.get("type", "")),
                        context_wamid=(msg.get("context") or {}).get("id") or None,
                    )
                )

            for st in value.get("statuses") or []:
                items.append(
                    StatusUpdate(
                        phone_number_id=phone_number_id,
                        wamid=str(st.get("id", "")),
                        status=str(st.get("status", "")),
                        timestamp=_ts(st.get("timestamp")),
                        recipient_id=str(st.get("recipient_id", "")),
                        errors=list(st.get("errors") or []),
                    )
                )
    return items
