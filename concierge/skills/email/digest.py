"""Phase 1: "what should I read?" -> counts per category + one message per important email.

Steps:
  1. Read Inbox metadata for the range from the mailbox (newest first, capped)
  2. For each email decide its category:
       VIP sender                    -> important (never sent to the classifier)
       already sorted earlier        -> reuse the stored category (no new AI cost)
       new, or "unsorted" last time  -> send to the classifier in batches
  3. Save METADATA + category to email_index (bodyPreview is dropped here)
  4. WhatsApp: summary counts, then each important email with an "Open in Outlook" button
  5. Remember where this digest ended (for "since you last checked")

If the classifier fails (timeout, refusal, error), those emails are stored as
"unsorted", the MD is told, and they are retried next time. VIP sorting still works.
"""

from dataclasses import dataclass, field

from concierge.brain.classifier import CATEGORIES, EmailForAI
from concierge.brain.prompts import CLASSIFY_PROMPT_VERSION
from concierge.platform.db import CONTACTS, EMAIL_INDEX
from concierge.platform.deps import Deps
from concierge.connectors.mail.outlook import EmailMeta, MailboxError
from concierge.platform.logging_setup import log_event
from concierge.skills.email.refs import email_ref, remember
from concierge.skills.email.time_range import TimeRange
from concierge.skills.email.urgency import keyword_urgency
from concierge.skills.email.vip import load_vip_matcher
from concierge.platform.timeutil import format_local

CATEGORY_LINES = [
    ("important", "🔴 Important"),
    ("needs_reply", "🟠 Needs reply"),
    ("fyi", "🟢 FYI"),
    ("promotional", "⚪ Promotional"),
]
VIP_REASON = "VIP sender"
PREVIEW_MAX_CHARS = 300  # what the classifier sees of bodyPreview (Graph gives ~255 anyway)


@dataclass
class Decision:
    category: str  # one of CATEGORIES or "unsorted"
    source: str  # "vip" | "ai" | "cached" | "fallback"
    reason: str = ""
    ai_category: str | None = None
    agent_run_id: object = None
    urgent: bool = False  # needs the MD within about a day (AI, or the keyword rule for VIPs)
    deadline: str = ""  # as the email states it, e.g. "today 5 pm"


@dataclass
class DigestReport:
    total: int = 0
    counts: dict = field(default_factory=dict)
    truncated: bool = False
    classified_now: int = 0
    unsorted: int = 0
    important_sent: int = 0
    mailbox_error: bool = False


@dataclass
class Collected:
    """Steps 1-3 of the digest: the emails in a range, sorted and indexed, nothing sent yet."""
    emails: list[EmailMeta]  # newest first
    decisions: dict[str, Decision]
    report: DigestReport

    def in_category(self, category: str) -> list[EmailMeta]:
        return [e for e in self.emails if self.decisions[e.graph_id].category == category]


async def collect_emails(deps: Deps, time_range: TimeRange) -> Collected:
    """Read the range, decide every email's category (VIP / cached / AI), store the index.
    Raises MailboxError if the mailbox can't be read. Used by the digest and by the assistant's tools."""
    report = DigestReport()
    limit = deps.settings.max_emails_per_run
    emails = await deps.mailbox.list_messages(time_range.start, time_range.end, limit + 1)  # 1.
    if len(emails) > limit:
        emails, report.truncated = emails[:limit], True
    report.total = len(emails)
    remember(deps, emails)

    decisions = await _decide_categories(deps, emails, report)  # 2.
    await _save_index(deps, emails, decisions)  # 3.

    counts = {c: 0 for c in (*CATEGORIES, "unsorted")}
    for d in decisions.values():
        counts[d.category] += 1
    report.counts = counts
    report.unsorted = counts["unsorted"]
    return Collected(emails, decisions, report)


async def run_digest(deps: Deps, contact: dict, time_range: TimeRange) -> DigestReport:
    settings = deps.settings
    try:
        collected = await collect_emails(deps, time_range)
    except MailboxError as exc:
        log_event("digest_mailbox_failed", level="error", error=str(exc))
        await deps.sender.send_text(contact, "I can't reach your mailbox right now. Please try again in a few minutes.")
        return DigestReport(mailbox_error=True)
    emails, decisions, report = collected.emails, collected.decisions, collected.report

    # 4. tell the MD
    important = collected.in_category("important")  # newest first
    await deps.sender.send_text(contact, format_summary(time_range.label, report, len(important),
                                                        settings.max_important_messages))
    for email in important[: settings.max_important_messages]:
        result = await _send_important(deps, contact, email, decisions[email.graph_id])
        if result.ok:
            report.important_sent += 1
            await deps.db[EMAIL_INDEX].update_one({"graph_id": email.graph_id},
                                                  {"$set": {"shown_to_md_at": deps.clock()}})

    # 5. remember where we stopped
    await deps.db[CONTACTS].update_one({"_id": contact["_id"]},
                                       {"$set": {"last_digest_until": time_range.end, "updated_at": deps.clock()}})
    log_event("digest_done", total=report.total, classified_now=report.classified_now,
              unsorted=report.unsorted, important_sent=report.important_sent, truncated=report.truncated)
    return report


async def _decide_categories(deps: Deps, emails: list[EmailMeta], report: DigestReport) -> dict[str, Decision]:
    ids = [e.graph_id for e in emails]
    stored = {doc["graph_id"]: doc
              for doc in await deps.db[EMAIL_INDEX].find({"graph_id": {"$in": ids}}).to_list(None)}
    vip = await load_vip_matcher(deps.db)

    decisions: dict[str, Decision] = {}
    to_classify: list[EmailMeta] = []
    for e in emails:
        old = stored.get(e.graph_id)
        if vip.is_vip(e.from_address):
            urgent, deadline = keyword_urgency(e.subject, e.body_preview)  # VIP emails never go to the AI
            decisions[e.graph_id] = Decision("important", "vip", VIP_REASON,
                                             ai_category=(old or {}).get("ai_category"),
                                             urgent=urgent, deadline=deadline)
        elif old and old.get("category") in CATEGORIES:
            decisions[e.graph_id] = Decision(old["category"], "cached", old.get("reason", ""),
                                             ai_category=old.get("ai_category"),
                                             urgent=old.get("urgent") is True, deadline=old.get("deadline") or "")
        else:
            to_classify.append(e)

    now_label = format_local(deps.clock(), deps.settings.timezone)
    batch_size = max(1, deps.settings.classify_batch_size)
    for start in range(0, len(to_classify), batch_size):
        batch = to_classify[start: start + batch_size]
        for_ai = [
            EmailForAI(n=i + 1, graph_id=e.graph_id, from_name=e.from_name, from_address=e.from_address,
                       subject=e.subject, received=format_local(e.received_at, deps.settings.timezone),
                       preview=e.body_preview[:PREVIEW_MAX_CHARS])
            for i, e in enumerate(batch)
        ]
        outcome = await deps.classifier.classify(for_ai, now_label)
        if not outcome.ok:
            log_event("digest_classify_batch_failed", level="warning", status=outcome.status, size=len(batch))
        for item, email in zip(for_ai, batch):
            if outcome.ok and item.n in outcome.results:
                category, reason = outcome.results[item.n]
                urgent, deadline = outcome.urgency.get(item.n, (False, ""))
                decisions[email.graph_id] = Decision(category, "ai", reason, ai_category=category,
                                                     agent_run_id=outcome.agent_run_id,
                                                     urgent=urgent, deadline=deadline)
                report.classified_now += 1
            else:
                decisions[email.graph_id] = Decision("unsorted", "fallback", "",
                                                     agent_run_id=outcome.agent_run_id)
    return decisions


async def _save_index(deps: Deps, emails: list[EmailMeta], decisions: dict[str, Decision]) -> None:
    """Upsert metadata + category. Deliberately does NOT include body_preview."""
    now = deps.clock()
    for e in emails:
        d = decisions[e.graph_id]
        if d.source == "cached":
            continue  # nothing new to write
        fields = {
            "graph_id": e.graph_id,
            "ref": email_ref(e.graph_id),
            "internet_message_id": e.internet_message_id,
            "conversation_id": e.conversation_id,
            "folder": "inbox",
            "from_name": e.from_name,
            "from_address": e.from_address,
            "md_in_to": deps.settings.md_mailbox.lower() in e.to_addresses,
            "subject": e.subject,
            "received_at": e.received_at,
            "web_link": e.web_link,
            "has_attachments": e.has_attachments,
            "graph_importance": e.importance,
            "category": d.category,
            "category_source": d.source,
            "ai_category": d.ai_category,
            "reason": d.reason,
            "urgent": d.urgent,
            "deadline": d.deadline,
            "agent_run_id": d.agent_run_id,
            "prompt_version": CLASSIFY_PROMPT_VERSION if d.source == "ai" else None,
            "classified_at": now if d.source in ("ai", "vip") else None,
            "updated_at": now,
        }
        await deps.db[EMAIL_INDEX].update_one(
            {"graph_id": e.graph_id},
            {"$set": fields, "$setOnInsert": {"created_at": now, "shown_to_md_at": None}},
            upsert=True,
        )


def format_summary(label: str, report: DigestReport, important_count: int, cap: int) -> str:
    noun = "email" if report.total == 1 else "emails"
    lines = [f"*{label}*: {report.total} {noun}"]
    if report.total == 0:
        return lines[0] + "\nNothing new in your inbox."
    for key, title in CATEGORY_LINES:
        lines.append(f"{title} {report.counts.get(key, 0)}")
    if report.unsorted:
        lines.append(f"⚫ Not sorted {report.unsorted}")
        lines.append("⚠️ AI sorting was unavailable for some emails. I'll retry next time you ask.")
    if report.truncated:
        lines.append(f"(Only the newest {report.total} emails were checked.)")
    if important_count == 0:
        lines.append("Nothing marked important.")
    elif important_count > cap:
        lines.append(f"Showing the {cap} newest of {important_count} important emails.")
    else:
        lines.append(f"Sending the {important_count} important one{'s' if important_count != 1 else ''} now.")
    return "\n".join(lines)


def format_important(email: EmailMeta, decision: Decision, tz_name: str) -> str:
    subject = email.subject.strip() or "(no subject)"
    sender = f"{email.from_name} <{email.from_address}>" if email.from_name else email.from_address
    lines = []
    if decision.source == "vip":
        lines.append("⭐ VIP")
    lines.append(f"*{subject}*")
    lines.append(f"From: {sender}")
    lines.append(format_local(email.received_at, tz_name))
    if decision.reason and decision.reason != VIP_REASON:
        lines.append(decision.reason)
    return "\n".join(lines)


async def _send_important(deps: Deps, contact: dict, email: EmailMeta, decision: Decision):
    body = format_important(email, decision, deps.settings.timezone)
    if email.web_link.startswith("https://"):
        return await deps.sender.send_link_button(contact, body, email.web_link, "Open in Outlook",
                                                  email_graph_id=email.graph_id)
    return await deps.sender.send_text(contact, body)
