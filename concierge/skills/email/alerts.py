"""The inbox watcher: reads new emails every few minutes and turns the ones that matter into alerts.

Nothing here needs the MD to write first. Every INBOX_WATCH_INTERVAL_SECONDS, orchestrator/watcher.py
calls watch_once for each bot that has the inbox watch on:
  1. read the Inbox since the last check (same pipeline as the digest: VIP / cached / AI,
     so every email is still sorted only once and "what should I read?" becomes instant)
  2. insert ONE row in `alerts` for every email that
       - matches a watch the MD set ("tell me when Alex replies", skills/email/watches.py) -> kind "watch"
       - or passes skills/email/urgency.should_alert                                        -> kind "urgent"
  3. decide what happens to it (the `delivery` field):
       would_send        - ready to go (urgent alerts stay here while ALERTS_WHATSAPP=false)
       held_quiet_hours  - urgent, arrived in quiet hours from a non-VIP sender
       over_daily_cap    - urgent, but the day's cap was already used (never sent)
       sent              - delivered on WhatsApp
       held_window       - his 24h window was closed; shown the moment he next writes
  4. deliver: watch alerts always, urgent alerts only if ALERTS_WHATSAPP=true. Through the
     normal sender gate, so free text inside the 24h window only. deliver_held() runs at the
     start of every message from the MD and sends what was held.

Watch alerts ignore the daily cap and quiet hours: he asked for them.
Alerts hold metadata only (sender, subject, time, reason, deadline), like email_index.
Read them with scripts/report_alerts.py. Templates (alerting outside the window) come later.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from concierge.platform.db import ALERTS, CONTACTS
from concierge.platform.deps import Deps
from concierge.connectors.mail.outlook import EmailMeta, MailboxError
from concierge.platform.logging_setup import log_event
from concierge.skills.email.digest import Collected, Decision, collect_emails
from concierge.skills.email.refs import email_ref
from concierge.skills.email.time_range import TimeRange
from concierge.skills.email.urgency import should_alert
from concierge.skills.email.watches import active_watches, describe, mark_fired, matches
from concierge.platform.timeutil import format_local, to_local

OVERLAP = timedelta(minutes=2)  # each check re-reads a little, in case an email landed late
MAX_CATCH_UP = timedelta(hours=24)  # a stuck watcher never looks further back than this
HELD_MAX_AGE = timedelta(days=3)  # held alerts older than this are not shown any more
HELD_MAX_MESSAGES = 10
COUNTS_TOWARDS_CAP = ["would_send", "sent", "held_window"]


@dataclass
class WatchState:
    since: datetime | None = None  # everything before this has been checked


@dataclass
class WatchResult:
    ok: bool
    checked: int = 0
    new_alerts: int = 0


def _parse_hhmm(text: str) -> time | None:
    try:
        hours, minutes = text.strip().split(":")
        return time(int(hours), int(minutes))
    except (ValueError, AttributeError):
        return None


def in_quiet_hours(now_utc: datetime, tz_name: str, start: str, end: str) -> bool:
    """True if local time is inside [start, end). Handles ranges over midnight ("22:00" to "07:00")."""
    s, e = _parse_hhmm(start), _parse_hhmm(end)
    if s is None or e is None or s == e:
        return False
    now = to_local(now_utc, tz_name).time()
    return s <= now < e if s < e else (now >= s or now < e)


def _local_midnight_utc(now_utc: datetime, tz_name: str) -> datetime:
    return to_local(now_utc, tz_name).replace(hour=0, minute=0, second=0, microsecond=0)


def format_alert(alert: dict, tz_name: str) -> str:
    if alert.get("kind") == "watch":
        lines = ["🔔 *The email you asked me to watch for*"]
    else:
        lines = ["🚨 *Urgent email*" + (" ⭐ VIP" if alert.get("vip") else "")]
    lines.append(f"*{(alert.get('subject') or '').strip() or '(no subject)'}*")
    lines.append(f"From: {alert.get('from_name') or alert.get('from_address')}")
    lines.append(format_local(alert["received_at"], tz_name))
    if alert.get("deadline"):
        lines.append(f"Deadline: {alert['deadline']}")
    if alert.get("watch_note"):
        lines.append(f"You asked: {alert['watch_note']}")
    elif alert.get("reason"):
        lines.append(alert["reason"])
    return "\n".join(lines)


async def record_alerts(deps: Deps, collected: Collected) -> list[dict]:
    """Insert an alert for every watched-for or urgent email that has none yet. Returns the new alerts, oldest first."""
    settings, now = deps.settings, deps.clock()
    watches = await active_watches(deps)
    new: list[dict] = []
    for email in reversed(collected.emails):  # oldest first, so the daily cap keeps the earliest
        decision = collected.decisions[email.graph_id]
        watch = next((w for w in watches if matches(w, email)), None)
        if watch is None and not should_alert(decision.category, decision.urgent, decision.reason):
            continue
        if await deps.db[ALERTS].find_one({"graph_id": email.graph_id}):
            continue
        vip = decision.source == "vip"
        if watch is not None:
            delivery = "would_send"
            watches.remove(watch)  # a watch fires once
            await mark_fired(deps, watch, email.graph_id, now)
        else:
            sent_today = await deps.db[ALERTS].count_documents({
                "created_at": {"$gte": _local_midnight_utc(now, settings.timezone)},
                "kind": "urgent", "delivery": {"$in": COUNTS_TOWARDS_CAP},
            })
            if sent_today >= settings.alert_daily_cap:
                delivery = "over_daily_cap"
            elif not vip and in_quiet_hours(now, settings.timezone, settings.alert_quiet_start, settings.alert_quiet_end):
                delivery = "held_quiet_hours"
            else:
                delivery = "would_send"
        alert = _alert_doc(email, decision, vip, delivery, now, watch)
        await deps.db[ALERTS].insert_one(alert)
        log_event("alert_recorded", ref=alert["ref"], kind=alert["kind"], delivery=delivery, vip=vip,
                  category=decision.category, deadline=decision.deadline)
        new.append(alert)
    return new


def _alert_doc(email: EmailMeta, decision: Decision, vip: bool, delivery: str, now: datetime,
               watch: dict | None = None) -> dict:
    return {
        "kind": "watch" if watch else "urgent",
        "watch_id": watch["_id"] if watch else None,
        "watch_note": (watch.get("note") or describe(watch)) if watch else "",
        "contact_id": watch["contact_id"] if watch else None,
        "graph_id": email.graph_id,
        "ref": email_ref(email.graph_id),
        "from_name": email.from_name,
        "from_address": email.from_address,
        "subject": email.subject,
        "received_at": email.received_at,
        "web_link": email.web_link,
        "category": decision.category,
        "vip": vip,
        "reason": "" if vip else decision.reason,
        "deadline": decision.deadline,
        "delivery": delivery,
        "wa_status": None,  # set when ALERTS_WHATSAPP tried to send it
        "created_at": now,
    }


def _may_deliver(deps: Deps, alert: dict) -> bool:
    return alert.get("kind") == "watch" or deps.settings.alerts_whatsapp


async def _send_alert(deps: Deps, contact: dict, alert: dict) -> bool:
    body = format_alert(alert, deps.settings.timezone)
    if (alert.get("web_link") or "").startswith("https://"):
        result = await deps.sender.send_link_button(contact, body, alert["web_link"], "Open in Outlook",
                                                    email_graph_id=alert["graph_id"])
    else:
        result = await deps.sender.send_text(contact, body, email_graph_id=alert["graph_id"])
    fields = {"wa_status": result.status}
    if result.ok:
        fields["delivery"], fields["sent_at"] = "sent", deps.clock()
    elif result.status == "blocked_window_closed":
        fields["delivery"] = "held_window"
    await deps.db[ALERTS].update_one({"graph_id": alert["graph_id"]}, {"$set": fields})
    return result.ok


async def deliver(deps: Deps, alerts: list[dict]) -> int:
    """Send the new alerts that are ready. A closed window turns them into held_window."""
    default = await deps.db[CONTACTS].find_one({"roles": "md", "active": True})
    sent = 0
    for alert in alerts:
        if alert["delivery"] != "would_send" or not _may_deliver(deps, alert):
            continue
        # A watch alert goes to the person who set the watch; other alerts to the MD contact.
        contact = default
        if alert.get("contact_id") is not None:
            contact = await deps.db[CONTACTS].find_one({"_id": alert["contact_id"], "active": True}) or None
        if contact:
            sent += await _send_alert(deps, contact, alert)
    return sent


async def deliver_held(deps: Deps, contact: dict) -> int:
    """Called when the MD writes (his window is open again): send what was held. Never raises."""
    try:
        now = deps.clock()
        held = await deps.db[ALERTS].find({
            "delivery": {"$in": ["held_window", "held_quiet_hours"]},
            "created_at": {"$gte": now - HELD_MAX_AGE},
        }).sort("created_at", 1).to_list(None)
        # held watch alerts belong to whoever set the watch; show each person only his own
        held = [a for a in held if _may_deliver(deps, a) and a.get("contact_id") in (None, contact["_id"])]
        if not held:
            return 0
        skipped = max(0, len(held) - HELD_MAX_MESSAGES)
        intro = f"While you were away, {len(held)} email{'s' if len(held) != 1 else ''} came in that you should see:"
        if skipped:
            intro += f"\n(showing the newest {HELD_MAX_MESSAGES})"
        if any(a.get("delivery") == "held_window" for a in held):
            intro += ("\n_I could not send this earlier: after 24 hours without a message from you, WhatsApp needs "
                      "billing on this number, which is still pending. Once billing is added, alerts will reach you at once._")
        await deps.sender.send_text(contact, intro)
        sent = 0
        for alert in held[-HELD_MAX_MESSAGES:]:
            sent += await _send_alert(deps, contact, alert)
        if skipped:
            await deps.db[ALERTS].update_many({"graph_id": {"$in": [a["graph_id"] for a in held[:skipped]]}},
                                              {"$set": {"delivery": "held_not_shown"}})
        log_event("alerts_held_delivered", held=len(held), sent=sent)
        return sent
    except Exception:
        log_event("alerts_held_failed", level="error", exc_info=True)
        return 0


async def watch_once(deps: Deps, state: WatchState) -> WatchResult:
    """One check of the Inbox. Never raises (a failed check is retried at the next tick)."""
    now = deps.clock()
    if state.since is None:
        state.since = now - timedelta(minutes=deps.settings.inbox_watch_startup_lookback_minutes)
    start = max(state.since - OVERLAP, now - MAX_CATCH_UP)
    try:
        collected = await collect_emails(deps, TimeRange(start, now, "Inbox watch"))
        new = await record_alerts(deps, collected)
        if new:
            await deliver(deps, new)
    except MailboxError as exc:
        log_event("inbox_watch_mailbox_failed", level="error", error=str(exc))
        return WatchResult(False)
    except Exception as exc:  # the watcher must survive any bug or outage
        log_event("inbox_watch_failed", level="error", exc_info=True, error=type(exc).__name__)
        return WatchResult(False)
    report = collected.report
    if report.unsorted == 0:
        state.since = now  # unsorted emails (AI was down) are looked at again next time
    log_event("inbox_watch_tick", checked=report.total, classified_now=report.classified_now,
              unsorted=report.unsorted, truncated=report.truncated, new_alerts=len(new))
    return WatchResult(True, report.total, len(new))
