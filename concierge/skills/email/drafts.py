"""Reply drafts: the ONLY way this app sends email (Phase 3a, "the MD confirms on WhatsApp").

Lifecycle of one draft (collection `drafts`):

    pending --SEND--> sending --> sent
       |                 '-----> send_failed
       |--CANCEL--> cancelled
       |--a newer draft--> superseded
       '--older than DRAFT_EXPIRY_HOURS--> (ignored, treated as expired)

Rules, all enforced here in code (Claude cannot change any of them):
  1. A draft is always a REPLY to an email that exists in the mailbox. No new emails, no forwards.
  2. Recipients are computed from that email's own headers (Reply-To or From; plus To/Cc for
     reply-all, minus the MD himself). Claude supplies only the text and reply / reply-all.
  3. The MD is shown the exact recipients, subject and text, with outside-company recipients
     flagged. That preview is built here, not written by Claude.
  4. Nothing is sent until the MD himself answers SEND. Inside the company he may tap the Send
     button; when any recipient is outside the company there is no button and he must type SEND. Claude has
     no tool that sends. The confirmation is matched in orchestrator/router.py before Claude sees it.
  5. One pending draft per contact. One send per draft: pending -> sending is an atomic update,
     so a double tap sends once. A failed send is never retried automatically (it may have gone out).
  6. Every draft keeps who asked, when it was confirmed and by which WhatsApp message, and the outcome.
"""

import html
import re
from dataclasses import dataclass
from datetime import timedelta

from pymongo import ReturnDocument

from concierge.platform.db import DRAFTS
from concierge.platform.deps import Deps
from concierge.connectors.mail.outlook import MailboxError, Person, ReplyContext
from concierge.platform.logging_setup import current_request_id, log_event

BODY_MAX_CHARS = 3000
PREVIEW_BUTTONS_MAX = 1000  # WhatsApp button messages allow 1024 body characters
SEND_WORDS = {"send", "send it", "send now", "yes send", "yes send it", "ok send", "ok send it", "confirm", "confirm send"}
CANCEL_WORDS = {"cancel", "cancel it", "discard", "discard it", "dont send", "do not send", "don't send"}
NO_DRAFT = "There is no draft waiting to be sent."
FOOTER = "Reply *SEND* to send it, *CANCEL* to discard, or tell me what to change."


def command(text: str) -> str | None:
    """'send' / 'cancel' if the MD's whole message is one of the confirmation phrases, else None."""
    cleaned = re.sub(r"[^\w\s']", "", (text or "").lower())
    cleaned = " ".join(cleaned.split())
    if cleaned in SEND_WORDS:
        return "send"
    if cleaned in CANCEL_WORDS:
        return "cancel"
    return None


@dataclass
class DraftResult:
    ok: bool
    message: str  # for Claude (tool result) - never email content
    draft_id: object = None


def internal_domains(settings) -> set[str]:
    domains = {d.strip().lower() for d in (settings.internal_domains or "").split(",") if d.strip()}
    if "@" in settings.md_mailbox:
        domains.add(settings.md_mailbox.split("@", 1)[1].lower())
    return domains


def is_external(address: str, domains: set[str]) -> bool:
    domain = address.rsplit("@", 1)[-1].lower()
    return not any(domain == d or domain.endswith("." + d) for d in domains)


def compute_recipients(ctx: ReplyContext, md_mailbox: str, reply_all: bool) -> tuple[list[Person], list[Person]]:
    """(to, cc) for a reply, from the original email's headers only."""
    me = md_mailbox.lower()
    seen: set[str] = {me}

    def unique(people: list[Person]) -> list[Person]:
        out = []
        for p in people:
            if p.address and p.address not in seen:
                seen.add(p.address)
                out.append(p)
        return out

    to = unique(ctx.reply_to or [ctx.sender])
    cc: list[Person] = []
    if reply_all:
        to += unique(ctx.to)
        cc = unique(ctx.cc)
    return to, cc


def reply_subject(subject: str) -> str:
    subject = (subject or "").strip() or "(no subject)"
    return subject if re.match(r"(?i)^re\s*:", subject) else f"RE: {subject}"


def body_to_html(text: str) -> str:
    """Plain text -> the HTML Graph puts above the quoted original. Everything is escaped."""
    return html.escape(text).replace("\n", "<br>")


def format_preview(draft: dict, domains: set[str]) -> str:
    def people(rows: list[dict]) -> str:
        parts = []
        for r in rows:
            label = Person(r.get("name", ""), r["address"]).label()
            parts.append(label + (" ⚠️ outside the company" if is_external(r["address"], domains) else ""))
        return ", ".join(parts)

    lines = ["✉️ *Draft reply* (not sent yet)", f"*To:* {people(draft['to'])}"]
    if draft["cc"]:
        lines.append(f"*Cc:* {people(draft['cc'])}")
    lines += [f"*Subject:* {draft['subject']}", "", draft["body"], ""]
    return "\n".join(lines)


async def find_pending(deps: Deps, contact: dict) -> dict | None:
    return await deps.db[DRAFTS].find_one(
        {"requested_by": contact["_id"], "status": "pending", "expires_at": {"$gt": deps.clock()}},
        sort=[("created_at", -1)],
    )


async def create_reply_draft(deps: Deps, contact: dict, graph_id: str, body: str, reply_all: bool) -> DraftResult:
    """Build the draft from the original email's headers, store it as pending and show it to the MD."""
    body = (body or "").strip()
    if not body:
        return DraftResult(False, "The reply text is empty.")
    if len(body) > BODY_MAX_CHARS:
        return DraftResult(False, f"The reply is too long ({len(body)} characters, max {BODY_MAX_CHARS}). Shorten it.")
    signature = deps.settings.reply_signature.replace("\\n", "\n").strip()
    if signature and not body.endswith(signature):
        body = f"{body}\n\n{signature}"

    try:
        ctx = await deps.mailbox.get_reply_context(graph_id)
    except MailboxError as exc:
        log_event("draft_context_failed", level="error", error=str(exc))
        return DraftResult(False, "The original email could not be read, so no draft was made. Tell the MD to try again.")
    to, cc = compute_recipients(ctx, deps.settings.md_mailbox, reply_all)
    if not to:
        return DraftResult(False, "That email has no one to reply to (it was sent by the MD himself or has no sender).")

    now = deps.clock()
    await deps.db[DRAFTS].update_many({"requested_by": contact["_id"], "status": "pending"},
                                      {"$set": {"status": "superseded", "updated_at": now}})
    domains = internal_domains(deps.settings)
    draft = {
        "status": "pending",
        "kind": "reply_all" if reply_all else "reply",
        "requested_by": contact["_id"],
        "request_id": current_request_id(),
        "in_reply_to_graph_id": graph_id,
        "to": [{"name": p.name, "address": p.address} for p in to],
        "cc": [{"name": p.name, "address": p.address} for p in cc],
        "external_recipients": sorted(p.address for p in to + cc if is_external(p.address, domains)),
        "subject": reply_subject(ctx.subject),
        "body": body,
        "created_at": now,
        "updated_at": now,
        "expires_at": now + timedelta(hours=deps.settings.draft_expiry_hours),
        "history": [{"status": "pending", "at": now}],
    }
    inserted = await deps.db[DRAFTS].insert_one(draft)

    preview = format_preview(draft, domains)
    shown = None
    footer = FOOTER
    if draft["external_recipients"]:
        # Outside the company: no Send button, so a stray tap can't send. He must type the word.
        footer = "⚠️ This goes *outside the company*. Read it once more, then type *SEND* to send it, *CANCEL* to discard, or tell me what to change."
    elif len(preview) <= PREVIEW_BUTTONS_MAX:
        shown = await deps.sender.send_buttons(contact, preview.rstrip(), [("draft_send", "Send"), ("draft_cancel", "Cancel")],
                                               email_graph_id=graph_id)
    if shown is None or not shown.ok:  # too long for buttons, or Meta refused the button message
        shown = await deps.sender.send_text(contact, preview + footer, email_graph_id=graph_id)
    if not shown.ok:
        await deps.db[DRAFTS].update_one({"_id": inserted.inserted_id},
                                         {"$set": {"status": "cancelled", "updated_at": deps.clock()},
                                          "$push": {"history": {"status": "cancelled", "at": deps.clock(), "note": "preview not delivered"}}})
        return DraftResult(False, "The draft could not be shown to the MD, so it was discarded.")
    await deps.db[DRAFTS].update_one({"_id": inserted.inserted_id}, {"$set": {"preview_wamid": shown.wamid}})
    log_event("draft_created", kind=draft["kind"], to=len(to), cc=len(cc), external=len(draft["external_recipients"]),
              chars=len(body))
    note = ""
    if not reply_all:
        all_to, all_cc = compute_recipients(ctx, deps.settings.md_mailbox, True)
        others = len(all_to) + len(all_cc) - len(to)
        if others > 0:
            note = (f" Note for him: {others} other {'person' if others == 1 else 'people'} on the original email "
                    "will NOT get this reply; he can say 'reply all' to include them.")
    return DraftResult(True, "The draft was shown to the MD with its recipients and full text. It is NOT sent. "
                             "He must answer SEND himself. Do not repeat the draft; say at most one short line." + note,
                       draft_id=inserted.inserted_id)


async def confirm_send(deps: Deps, contact: dict, confirm_wamid: str | None = None) -> None:
    """The MD said SEND: send the pending draft exactly once and tell him the outcome."""
    now = deps.clock()
    draft = await deps.db[DRAFTS].find_one_and_update(
        {"requested_by": contact["_id"], "status": "pending", "expires_at": {"$gt": now}},
        {"$set": {"status": "sending", "confirmed_at": now, "confirm_wamid": confirm_wamid, "updated_at": now},
         "$push": {"history": {"status": "sending", "at": now}}},
        sort=[("created_at", -1)],
        return_document=ReturnDocument.AFTER,
    )
    if draft is None:
        await deps.sender.send_text(contact, NO_DRAFT)
        return

    to = [Person(r.get("name", ""), r["address"]) for r in draft["to"]]
    cc = [Person(r.get("name", ""), r["address"]) for r in draft["cc"]]
    try:
        await deps.mailbox.send_reply(draft["in_reply_to_graph_id"], body_to_html(draft["body"]), to, cc)
    except MailboxError as exc:
        done = deps.clock()
        await deps.db[DRAFTS].update_one(
            {"_id": draft["_id"]},
            {"$set": {"status": "send_failed", "error": str(exc)[:300], "updated_at": done},
             "$push": {"history": {"status": "send_failed", "at": done}}})
        log_event("draft_send_failed", level="error", error=str(exc))
        await deps.sender.send_text(
            contact, "⚠️ I could not send it. Please check your Sent Items in Outlook before asking me to try again.",
            email_graph_id=draft["in_reply_to_graph_id"])
        return

    done = deps.clock()
    await deps.db[DRAFTS].update_one({"_id": draft["_id"]},
                                     {"$set": {"status": "sent", "sent_at": done, "updated_at": done},
                                      "$push": {"history": {"status": "sent", "at": done}}})
    log_event("draft_sent", kind=draft["kind"], to=len(to), cc=len(cc))
    names = ", ".join(p.name or p.address for p in to)
    await deps.sender.send_text(contact, f"✅ Sent to {names}.\n*{draft['subject']}*",
                                email_graph_id=draft["in_reply_to_graph_id"])


async def cancel(deps: Deps, contact: dict) -> bool:
    """The MD said CANCEL. Returns False when there was nothing to cancel."""
    now = deps.clock()
    draft = await deps.db[DRAFTS].find_one_and_update(
        {"requested_by": contact["_id"], "status": "pending", "expires_at": {"$gt": now}},
        {"$set": {"status": "cancelled", "updated_at": now}, "$push": {"history": {"status": "cancelled", "at": now}}},
        sort=[("created_at", -1)],
    )
    if draft is None:
        return False
    log_event("draft_cancelled")
    await deps.sender.send_text(contact, "Draft discarded. Nothing was sent.")
    return True
