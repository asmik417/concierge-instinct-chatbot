"""Watches: "tell me when Alex replies".

The MD asks the assistant to watch for an email; the assistant stores a watch here
(tools.py: watch_for_email). The inbox watcher (skills/email/alerts.py) checks every new
email against the active watches and turns the first match into an alert, which is
delivered on WhatsApp at once if his 24h window is open, or held and shown the moment
he next writes.

A watch matches an email received AFTER the watch was made when:
  - every word of `sender` is in the sender's name or address (if `sender` is set), and
  - the email is in the watched thread (if `conversation_id` is set).
A watch fires once and is then closed. It expires after `days` (default 7).
"""

from datetime import datetime, timedelta

from concierge.platform.db import WATCHES
from concierge.platform.deps import Deps
from concierge.connectors.mail.outlook import EmailMeta
from concierge.platform.timeutil import as_utc

DEFAULT_DAYS = 7
MAX_DAYS = 30
MAX_ACTIVE = 20
NOTE_MAX_CHARS = 120


def sender_words(text: str) -> list[str]:
    return [w for w in (text or "").lower().replace(",", " ").split() if w][:6]


async def active_watches(deps: Deps, contact_id=None) -> list[dict]:
    query: dict = {"active": True, "expires_at": {"$gt": deps.clock()}}
    if contact_id is not None:
        query["contact_id"] = contact_id
    return await deps.db[WATCHES].find(query).sort("created_at", 1).to_list(None)


async def create_watch(deps: Deps, contact: dict, sender: str, conversation_id: str, thread_subject: str,
                       note: str, days: int) -> dict | None:
    """Returns the new watch, or None if the MD already has MAX_ACTIVE watches."""
    if len(await active_watches(deps, contact["_id"])) >= MAX_ACTIVE:
        return None
    now = deps.clock()
    watch = {
        "contact_id": contact["_id"],
        "sender_words": sender_words(sender),
        "conversation_id": conversation_id or "",
        "thread_subject": (thread_subject or "")[:200],
        "note": " ".join((note or "").split())[:NOTE_MAX_CHARS],
        "active": True,
        "created_at": now,
        "expires_at": now + timedelta(days=min(max(int(days), 1), MAX_DAYS)),
        "fired_at": None,
        "fired_graph_id": None,
    }
    result = await deps.db[WATCHES].insert_one(watch)
    watch["_id"] = result.inserted_id
    return watch


async def cancel_watch(deps: Deps, contact: dict, number: int) -> dict | None:
    """Cancel the MD's n-th active watch (1 = oldest, as list_watches shows them)."""
    watches = await active_watches(deps, contact["_id"])
    if not 1 <= number <= len(watches):
        return None
    watch = watches[number - 1]
    await deps.db[WATCHES].update_one({"_id": watch["_id"]}, {"$set": {"active": False, "cancelled_at": deps.clock()}})
    return watch


def matches(watch: dict, email: EmailMeta) -> bool:
    if email.received_at <= as_utc(watch["created_at"]):
        return False  # only emails that arrive after he asked
    words, conversation = watch.get("sender_words") or [], watch.get("conversation_id") or ""
    if not words and not conversation:
        return False
    if conversation and email.conversation_id != conversation:
        return False
    hay = f"{email.from_name} {email.from_address}".lower()
    return all(w in hay for w in words)


async def mark_fired(deps: Deps, watch: dict, graph_id: str, now: datetime) -> None:
    await deps.db[WATCHES].update_one({"_id": watch["_id"]},
                                      {"$set": {"active": False, "fired_at": now, "fired_graph_id": graph_id}})


def describe(watch: dict) -> str:
    parts = []
    if watch.get("sender_words"):
        parts.append("from " + " ".join(watch["sender_words"]))
    if watch.get("conversation_id"):
        parts.append(f"in the thread '{watch.get('thread_subject') or 'that email'}'")
    return "an email " + " ".join(parts)
