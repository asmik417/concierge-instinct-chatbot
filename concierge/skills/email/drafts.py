"""Drafts (replies and new emails): the ONLY way this app sends email ("the person confirms on WhatsApp").

Lifecycle of one draft (collection `drafts`):

    pending --SEND--> sending --> sent
       |                 '-----> send_failed
       |--CANCEL--> cancelled
       |--a newer draft--> superseded
       '--older than DRAFT_EXPIRY_HOURS--> (ignored, treated as expired)

Rules, all enforced here in code (Claude cannot change any of them):
  1. A draft is a REPLY to an email that exists in the mailbox, or a NEW email. No forwards.
  2. Reply: recipients are computed from that email's own headers (Reply-To or From; plus To/Cc for
     reply-all, minus the MD himself). Claude supplies only the text and reply / reply-all.
     New email: Claude names the addresses, and code accepts an address only if it is in the
     person's own chat messages of the last 24 hours, or it is the sender of a non-promotional,
     non-suspicious email in email_index whom the person named in those messages (known_addresses).
     A name is never turned into an address by guessing. At most MAX_RECIPIENTS.
  3. The MD is shown the exact recipients, subject and text, with outside-company recipients
     flagged. That preview is built here, not written by Claude.
  4. Nothing is sent until the MD himself answers SEND. Inside the company he may tap the Send
     button; when any recipient is outside the company there is no button and he must type SEND. Claude has
     no tool that sends. The confirmation is matched in orchestrator/router.py before Claude sees it.
  5. One pending draft per contact. One send per draft: pending -> sending is an atomic update,
     so a double tap sends once. A failed send is never retried automatically (it may have gone out).
  6. Every draft keeps who asked, when it was confirmed and by which WhatsApp message, and the outcome.
  7. Attachments (new emails only) are files already on an email in this mailbox. The draft keeps only
     which file (email id, attachment id, name, size); the preview names each file and the email it
     comes from; the content is fetched from the mailbox at SEND and never stored here.
"""

import html
import re
from dataclasses import dataclass
from datetime import timedelta

from pymongo import ReturnDocument

from concierge.platform.db import DRAFTS, EMAIL_INDEX, WA_MESSAGES
from concierge.platform.deps import Deps
from concierge.connectors.mail.outlook import Attachment, MailboxError, Person, ReplyContext
from concierge.platform.logging_setup import current_request_id, log_event

BODY_MAX_CHARS = 3000
SUBJECT_MAX_CHARS = 200
MAX_RECIPIENTS = 10  # To + Cc of one new email
MAX_ATTACHMENTS = 5  # files on one new email
ATTACH_MAX_TOTAL_BYTES = 2_500_000  # together; they travel inside one Graph request (4 MB limit after encoding)
# A template blank: {client name}. Blank-shaped only (starts with a letter; letters, digits, spaces, _ - /),
# so "{1, 2}", JSON and code in an ordinary email are not mistaken for one.
BLANK_RE = re.compile(r"\{([A-Za-z][A-Za-z0-9 _/\-]{0,39})\}")
ADDRESS_RE = re.compile(r"^[a-z0-9][a-z0-9._%+\-]*@(?:[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?\.)+[a-z]{2,}$")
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

    title = "New email" if draft.get("kind") == "new" else "Draft reply"
    lines = [f"✉️ *{title}* (not sent yet)", f"*To:* {people(draft['to'])}"]
    if draft["cc"]:
        lines.append(f"*Cc:* {people(draft['cc'])}")
    lines.append(f"*Subject:* {draft['subject']}")
    for a in draft.get("attachments") or []:
        lines.append(f"📎 {shown(a['name'], 80)} ({size_label(a['size'])}), from the email "
                     f"\"{shown(a['email_subject'], 60)}\" by {shown(a['email_from'], 80)}")
    lines += ["", draft["body"], ""]
    return "\n".join(lines)


def shown(text: str, cap: int) -> str:
    """Sender-written text (file name, subject, display name) made safe to put in OUR preview: one line,
    no control characters, no WhatsApp formatting marks, capped. So it cannot forge a line of the preview."""
    text = "".join(ch for ch in (text or "") if ch.isprintable() or ch.isspace())
    text = re.sub(r"[*~`]", "", " ".join(text.split()))
    return text[:cap]


def file_name(name: str) -> str:
    """The name a file is sent under: the original without control characters or path parts."""
    name = " ".join("".join(ch if ch.isprintable() else " " for ch in (name or "")).split())
    name = name.replace("/", "-").replace("\\", "-")
    return name[:120] or "attachment"


def size_label(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB" if size >= 1_000_000 else f"{max(1, round(size / 1000))} KB"


async def find_pending(deps: Deps, contact: dict) -> dict | None:
    return await deps.db[DRAFTS].find_one(
        {"requested_by": contact["_id"], "status": "pending", "expires_at": {"$gt": deps.clock()}},
        sort=[("created_at", -1)],
    )


async def _store_and_show(deps: Deps, contact: dict, kind: str, graph_id: str | None, to: list[Person],
                          cc: list[Person], subject: str, body: str, attachments: list[dict] | None = None) -> DraftResult:
    """Store one pending draft (replacing any earlier one) and show it to the person. Shared by replies and new emails."""
    now = deps.clock()
    await deps.db[DRAFTS].update_many({"requested_by": contact["_id"], "status": "pending"},
                                      {"$set": {"status": "superseded", "updated_at": now}})
    domains = internal_domains(deps.settings)
    draft = {
        "status": "pending",
        "kind": kind,
        "requested_by": contact["_id"],
        "request_id": current_request_id(),
        "in_reply_to_graph_id": graph_id,
        "to": [{"name": p.name, "address": p.address} for p in to],
        "cc": [{"name": p.name, "address": p.address} for p in cc],
        "external_recipients": sorted(p.address for p in to + cc if is_external(p.address, domains)),
        "subject": subject,
        "body": body,
        "attachments": attachments or [],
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
    elif draft["attachments"]:
        # Files leaving the mailbox: the same care, also inside the company.
        footer = "📎 This email *carries files*. Check them, then type *SEND* to send it, *CANCEL* to discard, or tell me what to change."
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
    log_event("draft_created", kind=kind, to=len(to), cc=len(cc), external=len(draft["external_recipients"]),
              chars=len(body), attachments=len(attachments or []))
    return DraftResult(True, "shown", draft_id=inserted.inserted_id)


def _finish_body(deps: Deps, body: str, what: str) -> tuple[str, str | None]:
    """(text with the signature, None) or ("", why it was refused)."""
    body = (body or "").strip()
    if not body:
        return "", f"The {what} text is empty."
    if len(body) > BODY_MAX_CHARS:
        return "", f"The {what} is too long ({len(body)} characters, max {BODY_MAX_CHARS}). Shorten it."
    left = BLANK_RE.findall(body) if deps.settings.email_templates_enabled else []
    if left:  # a template blank nobody filled must never reach a client (only where templates are in use)
        return "", ("The text still has blanks that are not filled in: " + ", ".join("{" + b + "}" for b in left[:5]) +
                    ". Fill them from what the MD said, or ask him for what is missing.")
    signature = deps.settings.reply_signature.replace("\\n", "\n").strip()
    if signature and not body.endswith(signature):
        body = f"{body}\n\n{signature}"
    return body, None


# Words that never identify a person: too common in names, mailboxes and domains to count as "he named him".
_COMMON = {"the", "and", "for", "from", "mail", "email", "info", "team", "admin", "support", "sales", "noreply", "reply",
           "com", "net", "org", "gov", "edu", "ltd", "pvt", "inc", "llp", "www", "sir", "madam", "dear", "send", "write",
           "that", "this", "with", "about", "please", "group", "india", "office", "account", "accounts", "service",
           "services", "contact", "hello", "notification", "notifications", "alert", "alerts", "news", "update", "updates"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) >= 3 and w not in _COMMON}


def _sender_words(row: dict) -> set[str]:
    """Words that name this sender: his display name, the part before @, and the domain (without its ending)."""
    local, _, domain = (row.get("from_address") or "").partition("@")
    labels = domain.split(".")[:-1]  # drop the ending (com, in, ...); short ones like "co" fall to the length rule
    return _words(row.get("from_name", "")) | _words(local) | _words(" ".join(labels))


async def own_words(deps: Deps, contact: dict) -> str:
    """Everything the person himself sent us in the last 24 hours, lower case. Never our own messages."""
    since = deps.clock() - timedelta(hours=24)
    return " ".join([(d.get("text") or "").lower() async for d in deps.db[WA_MESSAGES].find(
        {"contact_id": contact["_id"], "direction": "in", "created_at": {"$gte": since}, "text": {"$type": "string"}})])


def named_by_him(typed: str, name: str) -> bool:
    """True if a distinctive word of `name` is in the person's own words."""
    return bool(_words(typed) & _words(name))


async def known_addresses(deps: Deps, contact: dict, wanted: list[str]) -> set[str]:
    """Which of `wanted` (lowercase addresses) may be written to. Decided in code, never by the model.

    1. The address itself is in one of the person's own WhatsApp messages of the last 24 hours
       (typed, pasted or forwarded by him: anything he sent us counts as his words).
    2. Or it is the sender of an email in this mailbox's index AND he named that sender: one of his
       messages of the last 24 hours contains a word from the sender's name, mailbox or domain.
       Promotional and suspicious emails never count. So "write to Alex" unlocks alex@..., and
       nothing an email says can unlock anyone he did not name himself."""
    typed = await own_words(deps, contact)
    typed_addresses = {t.strip(".-_") for t in re.findall(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+", typed)}
    known = {a for a in wanted if a in typed_addresses}
    rest = [a for a in wanted if a not in known]
    if rest:
        said = _words(typed)
        async for row in deps.db[EMAIL_INDEX].find({"from_address": {"$in": rest}}):
            if row.get("category") == "promotional" or str(row.get("reason") or "").lower().startswith("suspicious"):
                continue
            if said & _sender_words(row):
                known.add(row["from_address"])
    return known


async def resolve_attachments(deps: Deps, wanted: list[tuple[str, str]]) -> tuple[list[dict], str | None]:
    """[(email graph id, file name as asked)] -> the draft's attachment rows, or (.., why it was refused).
    A name must fit exactly one file on that email (the whole name, or a part of it)."""
    if len(wanted) > MAX_ATTACHMENTS:
        return [], f"Too many attachments (max {MAX_ATTACHMENTS} on one email)."
    rows, seen = [], set()
    for graph_id, asked in wanted:
        files = await deps.mailbox.list_attachments(graph_id)
        low = " ".join((asked or "").lower().split())
        hits = [f for f in files if f.name.lower() == low] or [f for f in files if low and low in f.name.lower()]
        if len(hits) != 1:
            names = ", ".join(shown(f.name, 80) for f in files) or "none"
            return [], (f"'{shown(asked, 80)}' does not fit exactly one file on that email. Its files: {names}. "
                        "Use the exact file name, or ask the MD which one.")
        if (graph_id, hits[0].attachment_id) in seen:
            continue
        seen.add((graph_id, hits[0].attachment_id))
        if hits[0].size <= 0:
            return [], f"The size of '{shown(hits[0].name, 80)}' is not known, so it cannot be attached here."
        ctx = await deps.mailbox.get_reply_context(graph_id)
        rows.append({"graph_id": graph_id, "attachment_id": hits[0].attachment_id, "name": file_name(hits[0].name),
                     "content_type": hits[0].content_type, "size": hits[0].size,
                     "email_subject": ctx.subject or "(no subject)",
                     "email_from": ctx.sender.label()})  # always with the address: a display name is free text
    total = sum(r["size"] for r in rows)
    if total > ATTACH_MAX_TOTAL_BYTES:
        return [], (f"The attachments are too big together ({size_label(total)}; the limit is "
                    f"{size_label(ATTACH_MAX_TOTAL_BYTES)}). Tell the MD to send large files from Outlook.")
    return rows, None


async def create_new_draft(deps: Deps, contact: dict, to: list[str], cc: list[str], subject: str, body: str,
                           attachments: list[tuple[str, str]] | None = None) -> DraftResult:
    """A NEW email (not a reply): validate the addresses, store it as pending and show it to the person."""
    body, problem = _finish_body(deps, body, "email")
    if problem:
        return DraftResult(False, problem)
    subject = " ".join((subject or "").split())
    if not subject:
        return DraftResult(False, "The subject is empty. Give a short subject line.")
    if len(subject) > SUBJECT_MAX_CHARS:
        return DraftResult(False, f"The subject is too long (max {SUBJECT_MAX_CHARS} characters).")
    if deps.settings.email_templates_enabled and BLANK_RE.search(subject):
        return DraftResult(False, "The subject still has a blank that is not filled in. Fill it or ask the MD.")

    me = deps.settings.md_mailbox.lower()
    seen: set[str] = {me}

    def clean(values) -> tuple[list[str], list[str]]:
        good, bad = [], []
        for v in values if isinstance(values, list) else []:
            address = str(v).strip().lower()
            if not ADDRESS_RE.match(address):
                bad.append(address[:60])
            elif address not in seen:
                seen.add(address)
                good.append(address)
        return good, bad

    to_list, bad_to = clean(to)
    cc_list, bad_cc = clean(cc)
    if bad_to or bad_cc:
        return DraftResult(False, "These are not complete email addresses: " + ", ".join(bad_to + bad_cc) +
                                  ". Ask the MD for the full address; never guess one.")
    if not to_list:
        return DraftResult(False, "There is no one in To. Ask the MD for the email address of the person to write to.")
    if len(to_list) + len(cc_list) > MAX_RECIPIENTS:
        return DraftResult(False, f"Too many recipients (max {MAX_RECIPIENTS} in To and Cc together).")
    known = await known_addresses(deps, contact, to_list + cc_list)
    unknown = [a for a in to_list + cc_list if a not in known]
    if unknown:
        log_event("draft_address_refused", level="warning", count=len(unknown))
        return DraftResult(False, "No draft was made. These addresses could not be verified (the MD did not type them "
                                  "in this chat, and did not name a known sender with that address): " + ", ".join(unknown) +
                                  ". Ask him to type the full email address himself; do not guess or build an address "
                                  "from a name.")

    files: list[dict] = []
    if attachments:
        try:
            files, problem = await resolve_attachments(deps, attachments)
        except MailboxError as exc:
            log_event("draft_attachment_failed", level="error", error=str(exc))
            return DraftResult(False, "The attachments could not be read from the mailbox, so no draft was made.")
        if problem:
            return DraftResult(False, problem)

    result = await _store_and_show(deps, contact, "new", None, [Person("", a) for a in to_list],
                                   [Person("", a) for a in cc_list], subject, body, files)
    if not result.ok:
        return result
    return DraftResult(True, "The new email was shown to the MD with its recipients, subject and full text. It is NOT "
                             "sent. He must answer SEND himself. Do not repeat it; say at most one short line.",
                       draft_id=result.draft_id)


async def create_reply_draft(deps: Deps, contact: dict, graph_id: str, body: str, reply_all: bool) -> DraftResult:
    """Build the draft from the original email's headers, store it as pending and show it to the MD."""
    body, problem = _finish_body(deps, body, "reply")
    if problem:
        return DraftResult(False, problem)

    try:
        ctx = await deps.mailbox.get_reply_context(graph_id)
    except MailboxError as exc:
        log_event("draft_context_failed", level="error", error=str(exc))
        return DraftResult(False, "The original email could not be read, so no draft was made. Tell the MD to try again.")
    to, cc = compute_recipients(ctx, deps.settings.md_mailbox, reply_all)
    if not to:
        return DraftResult(False, "That email has no one to reply to (it was sent by the MD himself or has no sender).")

    result = await _store_and_show(deps, contact, "reply_all" if reply_all else "reply", graph_id, to, cc,
                                   reply_subject(ctx.subject), body)
    if not result.ok:
        return result
    note = ""
    if not reply_all:
        all_to, all_cc = compute_recipients(ctx, deps.settings.md_mailbox, True)
        others = len(all_to) + len(all_cc) - len(to)
        if others > 0:
            note = (f" Note for him: {others} other {'person' if others == 1 else 'people'} on the original email "
                    "will NOT get this reply; he can say 'reply all' to include them.")
    return DraftResult(True, "The draft was shown to the MD with its recipients and full text. It is NOT sent. "
                             "He must answer SEND himself. Do not repeat the draft; say at most one short line." + note,
                       draft_id=result.draft_id)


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
    files: list[Attachment] = []
    try:  # fetch the files first: if one cannot be read, nothing has gone out and we can say so
        for a in draft.get("attachments") or []:
            got = await deps.mailbox.get_attachment(a["graph_id"], a["attachment_id"])
            files.append(Attachment(a["attachment_id"], a["name"], a["content_type"], a["size"], got.content_b64))
            if sum(len(f.content_b64) * 3 // 4 for f in files) > ATTACH_MAX_TOTAL_BYTES:  # the real size, not the reported one
                raise MailboxError("the attachments are larger than the limit")
    except MailboxError as exc:
        done = deps.clock()
        await deps.db[DRAFTS].update_one(
            {"_id": draft["_id"]},
            {"$set": {"status": "send_failed", "error": f"attachment: {str(exc)[:280]}", "updated_at": done},
             "$push": {"history": {"status": "send_failed", "at": done, "note": "attachment not read"}}})
        log_event("draft_attachment_failed", level="error", error=str(exc))
        await deps.sender.send_text(contact, "⚠️ I could not read an attachment from your mailbox, so *nothing was sent*. "
                                             "Ask me to prepare the email again.")
        return

    try:
        if draft.get("kind") == "new":
            await deps.mailbox.send_new(draft["subject"], body_to_html(draft["body"]), to, cc, files or None)
        else:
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
    log_event("draft_sent", kind=draft["kind"], to=len(to), cc=len(cc), attachments=len(files))
    names = ", ".join(p.name or p.address for p in to)
    with_files = f"\n📎 {len(files)} attachment{'s' if len(files) != 1 else ''}" if files else ""
    await deps.sender.send_text(contact, f"✅ Sent to {names}.\n*{draft['subject']}*{with_files}",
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
