"""Phase 2: the tools the assistant can call, and the code that runs them.

Every tool is read-only on the mailbox. The only side effects are WhatsApp
messages to the MD (get_digest, send_email_cards, the draft preview), rows in
email_index exactly as a normal digest writes them, and a PENDING row in drafts.
No tool sends email: draft_reply only prepares a draft the MD must confirm
himself with SEND (skills/email/drafts.py).

What goes to Claude (the tool result):
  get_digest, list_emails, find_emails  -> metadata only (sender, subject, time, category, reason)
  read_email                            -> the full text of ONE email, capped, inside <email_data>
Every tool result that contains email content is escaped JSON in an <email_data>
block, so an email can't pretend to be a tool result or an instruction.

Emails are named by short refs ("e3f9a2b1", see skills/email/refs.py). Inputs are
validated here before anything runs; a bad input gives Claude an error text,
never an exception.
"""

import re
from dataclasses import dataclass, field
from datetime import timedelta

from concierge.brain.prompts import READ_EMAIL_MAX_CHARS, email_data
from concierge.platform.db import EMAIL_INDEX
from concierge.platform.deps import Deps
from concierge.connectors.mail.outlook import EmailMeta, MailboxError
from concierge.skills.email.digest import VIP_REASON, Decision, collect_emails, format_important, run_digest
from concierge.skills.email.drafts import BODY_MAX_CHARS, create_reply_draft
from concierge.skills.email import watches
from concierge.skills.email.refs import email_ref, remember
from concierge.skills.email.time_range import MAX_DAYS, resolve_range
from concierge.platform.timeutil import format_local

LIST_MAX = 40  # most emails one list/find result carries
CARDS_MAX = 10  # most "Open in Outlook" cards one tool call sends
CATEGORY_CHOICES = ["important", "needs_reply", "fyi", "promotional", "all"]
WATCH_MAX_DAYS = watches.MAX_DAYS
REF_RE = re.compile(r"^[0-9a-f]{8}$")

TOOLS: list[dict] = [
    {
        "name": "get_digest",
        "description": ("Run the MD's normal email digest for a time range: counts per category, then the important "
                        "emails are sent to him as WhatsApp messages with Open in Outlook buttons. Use when he asks "
                        "what he should read, what is new, or for his emails of a period."),
        "input_schema": {
            "type": "object",
            "properties": {
                "range": {"type": "string",
                          "description": "The period in his words, e.g. 'today', 'yesterday', 'last 3 days', "
                                         "'since monday'. Empty string = since he last asked (max 3 days)."},
            },
            "required": ["range"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "list_emails",
        "description": ("List the emails of a period in one category (metadata only: ref, sender, subject, time, "
                        "category, reason). Use to find emails he refers to, e.g. 'the ones that need a reply'."),
        "input_schema": {
            "type": "object",
            "properties": {
                "range": {"type": "string", "description": "Period in his words; empty = last 24 hours."},
                "category": {"type": "string", "enum": CATEGORY_CHOICES},
            },
            "required": ["range", "category"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "find_emails",
        "description": ("Search recent Inbox emails by sender name, sender address or words in the subject. "
                        "Returns metadata only."),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to look for in the sender or subject."},
                "days": {"type": "integer",
                         "description": f"How many days back to search, 1 to {MAX_DAYS} (default 7)."},
            },
            "required": ["query", "days"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "read_email",
        "description": ("Get the full text of ONE email by its ref, to summarise or explain it. "
                        "Only for emails the MD asked about."),
        "input_schema": {
            "type": "object",
            "properties": {"ref": {"type": "string", "description": "The 8-character ref from a list, search, digest or quoted message."}},
            "required": ["ref"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "send_email_cards",
        "description": ("Send the MD one WhatsApp message per email (sender, subject, time) with an Open in Outlook "
                        f"button. At most {CARDS_MAX} refs. Use when he asks to see or open specific emails."),
        "input_schema": {
            "type": "object",
            "properties": {"refs": {"type": "array", "items": {"type": "string"},
                                    "description": f"Email refs, at most {CARDS_MAX}."}},
            "required": ["refs"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "draft_reply",
        "description": ("Prepare a reply to ONE email for the MD to approve. This does NOT send anything: the MD is "
                        "shown the recipients, subject and your text, and the reply goes out only if he then answers "
                        "SEND himself. Recipients are taken from the original email automatically; you cannot choose "
                        "or add them. Use only when the MD asks you to reply. Calling it again replaces the earlier "
                        "draft (use that for his changes)."),
        "input_schema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "The 8-character ref of the email being answered."},
                "body": {"type": "string",
                         "description": (f"The complete reply as plain text, at most {BODY_MAX_CHARS} characters: greeting, "
                                         "message, sign-off. No subject line, no quoted original, no formatting marks.")},
                "reply_all": {"type": "boolean",
                              "description": "true = also everyone on To/Cc of the original; false = only its sender."},
            },
            "required": ["ref", "body", "reply_all"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "watch_for_email",
        "description": ("Watch the MD's Inbox for a future email and tell him on WhatsApp when it arrives, e.g. 'tell me "
                        "when Alex replies'. Matches emails that arrive AFTER this call. Fires once, then ends. "
                        "Use only when the MD himself asks to be told."),
        "input_schema": {
            "type": "object",
            "properties": {
                "sender": {"type": "string",
                           "description": "Words that must all appear in the sender's name or address, e.g. 'alex' "
                                          "or 'bigbank'. Empty string only if thread_ref is given."},
                "thread_ref": {"type": "string",
                               "description": "Ref of an email whose conversation to watch (only replies in that "
                                              "thread match). Empty string = any email from the sender."},
                "note": {"type": "string",
                         "description": "What he asked, in at most 12 words, shown to him with the alert, e.g. "
                                        "'tell you when Alex replies about the tender'."},
                "days": {"type": "integer", "description": f"How long to watch, 1 to {WATCH_MAX_DAYS}. Use 7 unless he says otherwise."},
            },
            "required": ["sender", "thread_ref", "note", "days"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "list_watches",
        "description": "List what the MD has asked to be told about (active watches), numbered.",
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "cancel_watch",
        "description": "Stop one watch, by its number from list_watches. Only when the MD asks.",
        "input_schema": {
            "type": "object",
            "properties": {"number": {"type": "integer", "description": "The watch's number in list_watches."}},
            "required": ["number"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]


@dataclass
class ToolOutcome:
    ok: bool
    content: str  # what Claude gets back as the tool result
    graph_ids: list[str] = field(default_factory=list)  # emails whose data is in `content`
    sent_full_body: bool = False
    summary: str = ""  # one line for agent_runs.tool_calls (no email content)


@dataclass
class ToolSession:
    """What one assistant run has seen: EmailMeta by ref, so later tools (cards, read) have the metadata."""
    emails: dict[str, EmailMeta] = field(default_factory=dict)

    def add(self, emails: list[EmailMeta]) -> None:
        for e in emails:
            self.emails[email_ref(e.graph_id)] = e


def _meta(e: EmailMeta, tz: str, decision: Decision | None = None, stored: dict | None = None) -> dict:
    category = decision.category if decision else (stored or {}).get("category") or "unsorted"
    reason = decision.reason if decision else (stored or {}).get("reason") or ""
    row = {
        "ref": email_ref(e.graph_id),
        "from_name": e.from_name,
        "from_address": e.from_address,
        "subject": e.subject,
        "received": format_local(e.received_at, tz),
        "category": category,
        "has_attachments": e.has_attachments,
    }
    if reason and reason != VIP_REASON:
        row["reason"] = reason
    if (decision and decision.source == "vip") or (stored or {}).get("category_source") == "vip":
        row["vip"] = True
    return row


async def run_tool(deps: Deps, contact: dict, session: ToolSession, name: str, args: dict) -> ToolOutcome:
    """Validate and run one tool. Never raises."""
    try:
        handler = HANDLERS.get(name)
        if handler is None:
            return ToolOutcome(False, f"Unknown tool '{name}'.", summary="unknown tool")
        if not isinstance(args, dict):
            return ToolOutcome(False, "Tool input must be an object.", summary="bad input")
        return await handler(deps, contact, session, args)
    except MailboxError as exc:
        return ToolOutcome(False, "The mailbox could not be read right now. Tell the MD to try again in a few minutes.",
                           summary=f"mailbox error: {exc}")
    except Exception as exc:  # a bug in a tool must not kill the conversation
        return ToolOutcome(False, "That tool failed. Answer with what you have, or tell the MD to try again.",
                           summary=f"tool crashed: {type(exc).__name__}")


def _range(deps: Deps, contact: dict, text: str, default_mode: str):
    return resolve_range(text or "", now_utc=deps.clock(), tz_name=deps.settings.timezone,
                         last_digest_until=contact.get("last_digest_until"), default_mode=default_mode)


async def tool_get_digest(deps: Deps, contact: dict, session: ToolSession, args: dict) -> ToolOutcome:
    time_range = _range(deps, contact, str(args.get("range", "")), deps.settings.default_lookback)
    report = await run_digest(deps, contact, time_range)
    if report.mailbox_error:
        return ToolOutcome(False, "The mailbox could not be read; the MD has already been told.", summary="mailbox error")
    tz = deps.settings.timezone
    # run_digest already stored the index and the refs; fetch what it marked important for the result
    docs = await deps.db[EMAIL_INDEX].find(
        {"received_at": {"$gte": time_range.start, "$lt": time_range.end}, "category": "important"}
    ).sort("received_at", -1).limit(deps.settings.max_important_messages).to_list(None)
    important = [{"ref": d.get("ref") or email_ref(d["graph_id"]), "from_name": d.get("from_name", ""),
                  "from_address": d.get("from_address", ""), "subject": d.get("subject", ""),
                  "received": format_local(d["received_at"], tz), "reason": d.get("reason", "")} for d in docs]
    payload = {"range": time_range.label, "total": report.total, "counts": report.counts,
               "important_sent_to_md": report.important_sent, "important": important,
               "note": "The summary and these important emails were ALREADY sent to the MD as messages. "
                       "Do not repeat them; add at most one short line if useful."}
    return ToolOutcome(True, email_data(payload), graph_ids=[d["graph_id"] for d in docs],
                       summary=f"{time_range.label}: {report.total} emails, {report.important_sent} cards sent")


async def tool_list_emails(deps: Deps, contact: dict, session: ToolSession, args: dict) -> ToolOutcome:
    category = str(args.get("category", "all"))
    if category not in CATEGORY_CHOICES:
        return ToolOutcome(False, f"category must be one of {CATEGORY_CHOICES}.", summary="bad category")
    time_range = _range(deps, contact, str(args.get("range", "")), "last_24h")
    collected = await collect_emails(deps, time_range)
    session.add(collected.emails)
    emails = collected.emails if category == "all" else collected.in_category(category)
    rows = [_meta(e, deps.settings.timezone, collected.decisions[e.graph_id]) for e in emails[:LIST_MAX]]
    payload = {"range": time_range.label, "category": category, "total_in_range": collected.report.total,
               "matching": len(emails), "shown": len(rows), "emails": rows}
    return ToolOutcome(True, email_data(payload), graph_ids=[e.graph_id for e in emails[:LIST_MAX]],
                       summary=f"{time_range.label} {category}: {len(emails)} of {collected.report.total}")


def _matches(e: EmailMeta, words: list[str]) -> bool:
    hay = f"{e.from_name} {e.from_address} {e.subject}".lower()
    return all(w in hay for w in words)


async def tool_find_emails(deps: Deps, contact: dict, session: ToolSession, args: dict) -> ToolOutcome:
    words = [w for w in re.split(r"\s+", str(args.get("query", "")).lower().strip()) if w]
    if not words:
        return ToolOutcome(False, "query must contain at least one word.", summary="empty query")
    try:
        days = int(args.get("days", 7))
    except (TypeError, ValueError):
        days = 7
    days = min(max(days, 1), MAX_DAYS)
    now = deps.clock()
    emails = await deps.mailbox.list_messages(now - timedelta(days=days), now, deps.settings.max_emails_per_run)
    remember(deps, emails)
    session.add(emails)
    hits = [e for e in emails if _matches(e, words)]  # newest first
    ids = [e.graph_id for e in hits[:LIST_MAX]]
    stored = {d["graph_id"]: d for d in await deps.db[EMAIL_INDEX].find({"graph_id": {"$in": ids}}).to_list(None)}
    rows = [_meta(e, deps.settings.timezone, stored=stored.get(e.graph_id)) for e in hits[:LIST_MAX]]
    payload = {"query": " ".join(words), "days": days, "searched": len(emails), "matching": len(hits),
               "shown": len(rows), "emails": rows}
    return ToolOutcome(True, email_data(payload), graph_ids=ids,
                       summary=f"'{' '.join(words)}' in {days}d: {len(hits)} of {len(emails)}")


async def _resolve(deps: Deps, session: ToolSession, ref: str) -> tuple[str | None, EmailMeta | None, dict | None]:
    """ref -> (graph_id, EmailMeta if seen in this run, email_index doc if stored)."""
    ref = (ref or "").strip().lower()
    if not REF_RE.match(ref):
        return None, None, None
    meta = session.emails.get(ref)
    graph_id = meta.graph_id if meta else deps.email_refs.get(ref)
    doc = None
    if graph_id:
        doc = await deps.db[EMAIL_INDEX].find_one({"graph_id": graph_id})
    else:
        doc = await deps.db[EMAIL_INDEX].find_one({"ref": ref})
        graph_id = doc["graph_id"] if doc else None
    return graph_id, meta, doc


async def tool_read_email(deps: Deps, contact: dict, session: ToolSession, args: dict) -> ToolOutcome:
    ref = str(args.get("ref", ""))
    graph_id, meta, doc = await _resolve(deps, session, ref)
    if not graph_id:
        return ToolOutcome(False, f"No email with ref '{ref[:12]}'. Use list_emails or find_emails to get a valid ref.",
                           summary=f"unknown ref {ref[:12]}")
    body = await deps.mailbox.get_message_body(graph_id)
    body = " ".join(body.split("\r"))  # Graph text bodies carry \r\n
    truncated = len(body) > READ_EMAIL_MAX_CHARS
    if truncated:
        body = body[:READ_EMAIL_MAX_CHARS]
    tz = deps.settings.timezone
    if meta:
        head = _meta(meta, tz, stored=doc)
    elif doc:
        head = {"ref": ref, "from_name": doc.get("from_name", ""), "from_address": doc.get("from_address", ""),
                "subject": doc.get("subject", ""), "received": format_local(doc["received_at"], tz),
                "category": doc.get("category", "unsorted")}
    else:
        head = {"ref": ref}
    payload = {**head, "body": body, "body_truncated": truncated}
    return ToolOutcome(True, email_data(payload), graph_ids=[graph_id], sent_full_body=True,
                       summary=f"read {ref} ({len(body)} chars{', truncated' if truncated else ''})")


async def tool_send_email_cards(deps: Deps, contact: dict, session: ToolSession, args: dict) -> ToolOutcome:
    refs = args.get("refs")
    if not isinstance(refs, list) or not refs:
        return ToolOutcome(False, "refs must be a non-empty list.", summary="bad refs")
    sent, missing = 0, []
    for ref in [str(r) for r in refs][:CARDS_MAX]:
        graph_id, meta, doc = await _resolve(deps, session, ref)
        if meta is None and doc is not None:
            meta = EmailMeta(graph_id=doc["graph_id"], subject=doc.get("subject", ""), from_name=doc.get("from_name", ""),
                             from_address=doc.get("from_address", ""), received_at=doc["received_at"],
                             web_link=doc.get("web_link", ""))
        if meta is None:
            missing.append(ref)
            continue
        decision = Decision(doc.get("category", "unsorted") if doc else "unsorted",
                            doc.get("category_source", "") if doc else "", (doc or {}).get("reason", ""))
        body = format_important(meta, decision, deps.settings.timezone)
        if meta.web_link.startswith("https://"):
            result = await deps.sender.send_link_button(contact, body, meta.web_link, "Open in Outlook",
                                                        email_graph_id=meta.graph_id)
        else:
            result = await deps.sender.send_text(contact, body)
        if result.ok:
            sent += 1
    note = f"Sent {sent} card(s) to the MD."
    if missing:
        note += f" Unknown refs: {', '.join(m[:12] for m in missing)}."
    return ToolOutcome(True, note + " Do not repeat their contents; one short line is enough.",
                       summary=f"cards sent {sent}, unknown {len(missing)}")


async def tool_draft_reply(deps: Deps, contact: dict, session: ToolSession, args: dict) -> ToolOutcome:
    ref = str(args.get("ref", ""))
    graph_id, _meta_unused, _doc = await _resolve(deps, session, ref)
    if not graph_id:
        return ToolOutcome(False, f"No email with ref '{ref[:12]}'. Find the email first (list_emails / find_emails).",
                           summary=f"unknown ref {ref[:12]}")
    if not isinstance(args.get("reply_all"), bool):
        return ToolOutcome(False, "reply_all must be true or false.", summary="bad reply_all")
    result = await create_reply_draft(deps, contact, graph_id, str(args.get("body", "")), args["reply_all"])
    return ToolOutcome(result.ok, result.message, graph_ids=[graph_id],
                       summary=("draft shown to MD" if result.ok else "no draft") + f" for {ref}")


async def tool_watch_for_email(deps: Deps, contact: dict, session: ToolSession, args: dict) -> ToolOutcome:
    sender = str(args.get("sender", "")).strip()
    thread_ref = str(args.get("thread_ref", "")).strip()
    try:
        days = int(args.get("days", watches.DEFAULT_DAYS))
    except (TypeError, ValueError):
        days = watches.DEFAULT_DAYS
    days = min(max(days, 1), WATCH_MAX_DAYS)
    conversation_id, thread_subject = "", ""
    if thread_ref:
        graph_id, meta, doc = await _resolve(deps, session, thread_ref)
        conversation_id = (meta.conversation_id if meta else "") or (doc or {}).get("conversation_id") or ""
        thread_subject = (meta.subject if meta else "") or (doc or {}).get("subject") or ""
        if not conversation_id:
            return ToolOutcome(False, f"No email with ref '{thread_ref[:12]}' to take the thread from. Find it first, "
                                      "or watch by sender only.", summary=f"unknown ref {thread_ref[:12]}")
    if not watches.sender_words(sender) and not conversation_id:
        return ToolOutcome(False, "Give a sender, a thread_ref, or both.", summary="nothing to watch")
    watch = await watches.create_watch(deps, contact, sender, conversation_id, thread_subject,
                                       str(args.get("note", "")), days)
    if watch is None:
        return ToolOutcome(False, f"He already has {watches.MAX_ACTIVE} active watches. Ask him which to cancel first.",
                           summary="too many watches")
    window = "open" if deps.sender.window_open(contact) else "closed"
    until = format_local(watch["expires_at"], deps.settings.timezone)
    return ToolOutcome(True, f"Watching for {watches.describe(watch)} until {until}. The Inbox is checked every few "
                             f"minutes. His 24-hour WhatsApp window is {window} now: he is told at once while it is "
                             "open, otherwise the moment he next writes. Confirm in one short line.",
                       summary=f"watch set: {watches.describe(watch)}, {days}d")


async def tool_list_watches(deps: Deps, contact: dict, session: ToolSession, args: dict) -> ToolOutcome:
    rows = await watches.active_watches(deps, contact["_id"])
    tz = deps.settings.timezone
    payload = [{"number": i, "watching_for": watches.describe(w), "note": w.get("note", ""),
                "until": format_local(w["expires_at"], tz)} for i, w in enumerate(rows, 1)]
    return ToolOutcome(True, email_data({"active_watches": payload}), summary=f"{len(rows)} active watches")


async def tool_cancel_watch(deps: Deps, contact: dict, session: ToolSession, args: dict) -> ToolOutcome:
    try:
        number = int(args.get("number"))
    except (TypeError, ValueError):
        return ToolOutcome(False, "number must be a whole number from list_watches.", summary="bad number")
    watch = await watches.cancel_watch(deps, contact, number)
    if watch is None:
        return ToolOutcome(False, f"No active watch number {number}. Call list_watches.", summary="unknown watch")
    return ToolOutcome(True, f"Stopped watching for {watches.describe(watch)}.", summary=f"watch {number} cancelled")


HANDLERS = {
    "watch_for_email": tool_watch_for_email,
    "list_watches": tool_list_watches,
    "cancel_watch": tool_cancel_watch,
    "draft_reply": tool_draft_reply,
    "get_digest": tool_get_digest,
    "list_emails": tool_list_emails,
    "find_emails": tool_find_emails,
    "read_email": tool_read_email,
    "send_email_cards": tool_send_email_cards,
}
