"""The inbox watcher and urgent alerts (skills/email/alerts.py, services/urgency.py), all with fakes.

Fixture inbox at "now" (Mon 30 Nov 2026, 10:00 IST), last 24h: the only email the fake classifier
marks urgent in an alertable category is E11 ("Escalation ... Need your guidance today").
E08 says URGENT but is flagged Suspicious; it must never alert.
"""

from datetime import datetime, timedelta, timezone

from concierge.skills.email.tools import ToolSession, run_tool
from concierge.platform.db import ALERTS, CONTACTS, EMAIL_INDEX, WA_MESSAGES, WATCHES
from concierge.connectors.mail.outlook import MailboxError
from concierge.skills.email import watches
from concierge.skills.email.alerts import WatchState, deliver_held, in_quiet_hours, watch_once
from concierge.orchestrator.router import handle_inbound
from concierge.skills.email.refs import email_ref
from concierge.channels.whatsapp.parser import InboundMessage
from concierge.skills.email.urgency import keyword_urgency, should_alert
from scripts import report_alerts


def day_back(clock) -> WatchState:
    return WatchState(since=clock() - timedelta(hours=24))


def add_email(mailbox, id_: str, subject: str, preview: str, address: str, name: str = "Someone",
              minutes_ago: int = 5) -> None:
    mailbox.items.append({
        "id": id_, "internetMessageId": f"<{id_}@x>", "conversationId": id_, "received_minutes_ago": minutes_ago,
        "subject": subject, "from": {"emailAddress": {"name": name, "address": address}},
        "toRecipients": [{"emailAddress": {"name": "MD", "address": "md@example.com"}}],
        "webLink": f"https://outlook.office365.com/owa/?ItemID={id_}", "hasAttachments": False,
        "importance": "normal", "isRead": False, "bodyPreview": preview,
    })


async def alerts(fake_db) -> list[dict]:
    return await fake_db[ALERTS].find({}).sort("created_at", 1).to_list(None)


# ---------- recording ----------

async def test_watch_records_the_urgent_email_and_sends_nothing(deps, fake_db, wa_client, md_contact, clock, vips):
    result = await watch_once(deps, day_back(clock))
    assert result.ok and result.checked == 13 and result.new_alerts == 1
    [alert] = await alerts(fake_db)
    assert alert["graph_id"] == "AAMk-E11" and alert["delivery"] == "would_send" and alert["deadline"] == "today"
    assert alert["category"] == "important" and alert["vip"] is False and alert["wa_status"] is None
    assert wa_client.sent == []  # ALERTS_WHATSAPP is off: recorded only
    assert await fake_db[WA_MESSAGES].count_documents({}) == 0
    # the watcher sorted the whole range, so the index is filled for a later "what should I read?"
    assert await fake_db[EMAIL_INDEX].count_documents({}) == 13
    doc = await fake_db[EMAIL_INDEX].find_one({"graph_id": "AAMk-E11"})
    assert doc["urgent"] is True and doc["deadline"] == "today"


async def test_second_check_makes_no_duplicates_and_no_new_ai_calls(deps, fake_db, classifier, clock, vips):
    state = day_back(clock)
    await watch_once(deps, state)
    calls = classifier.calls
    clock.advance(minutes=5)
    assert state.since == clock() - timedelta(minutes=5)
    result = await watch_once(deps, state)
    assert result.ok and result.new_alerts == 0 and classifier.calls == calls
    assert len(await alerts(fake_db)) == 1


async def test_first_check_after_restart_looks_back_one_hour_only(deps, fake_db, mailbox, clock, vips):
    result = await watch_once(deps, WatchState())
    assert ("list_messages", clock() - timedelta(minutes=62), clock(), 301) in mailbox.calls
    assert result.new_alerts == 0  # E11 is 12 hours old


async def test_no_email_content_in_alerts(deps, fake_db, clock, vips):
    await watch_once(deps, day_back(clock))
    [alert] = await alerts(fake_db)
    assert "PREVIEW" not in str(alert) and "body_preview" not in alert


# ---------- the code rules ----------

async def test_marketing_and_suspicious_urgency_never_alert(deps, fake_db, mailbox, clock, vips):
    add_email(mailbox, "P1", "Offer ends today - 50% off", "Last chance, buy today.", "deals@shop.example")
    await watch_once(deps, day_back(clock))
    flagged = {a["graph_id"] for a in await alerts(fake_db)}
    assert flagged == {"AAMk-E11"}  # not P1 (promotional), not E08 ("URGENT", suspicious)
    assert (await fake_db[EMAIL_INDEX].find_one({"graph_id": "P1"}))["category"] == "promotional"


def test_should_alert_rule():
    assert should_alert("important", True, "Needs sign-off today")
    assert should_alert("needs_reply", True, "")
    assert not should_alert("important", False, "")
    assert not should_alert("promotional", True, "Sale ends today")
    assert not should_alert("fyi", True, "")
    assert not should_alert("important", True, "Suspicious: asks for gift cards")
    assert not should_alert("unsorted", True, "")


async def test_vip_urgency_is_keywords_in_code_not_ai(deps, fake_db, mailbox, classifier, clock, vips):
    add_email(mailbox, "V1", "Sanction terms", "Please confirm acceptance within 2 hours.", "rm@bigbank.example", "RM BigBank")
    await watch_once(deps, day_back(clock))
    alert = await fake_db[ALERTS].find_one({"graph_id": "V1"})
    assert alert["vip"] is True and alert["deadline"] == "within 2 hours" and alert["delivery"] == "would_send"
    assert alert["reason"] == ""
    assert "V1" not in {e.graph_id for e in classifier.seen}
    # the two fixture VIP emails have no urgent wording ("sign and return ... by Friday" is not urgent)
    assert await fake_db[ALERTS].find_one({"graph_id": "AAMk-E01"}) is None


def test_keyword_urgency():
    assert keyword_urgency("Board note", "kindly revert within an hour") == (True, "within 1 hour")
    assert keyword_urgency("Need this by EOD", "") == (True, "end of day")
    assert keyword_urgency("Signature needed", "please send by 5 pm") == (True, "today")
    assert keyword_urgency("URGENT: covenant waiver", "") == (True, "")
    assert keyword_urgency("Agenda for 5 December", "Papers will follow by Friday.") == (False, "")


# ---------- quiet hours and the daily cap ----------

def test_in_quiet_hours():
    def at(h, m=0):  # IST -> UTC
        return datetime(2026, 11, 30, h, m, tzinfo=timezone.utc) - timedelta(hours=5, minutes=30)
    assert in_quiet_hours(at(23), "Asia/Kolkata", "22:00", "07:00")
    assert in_quiet_hours(at(6, 59), "Asia/Kolkata", "22:00", "07:00")
    assert not in_quiet_hours(at(7), "Asia/Kolkata", "22:00", "07:00")
    assert not in_quiet_hours(at(12), "Asia/Kolkata", "22:00", "07:00")
    assert in_quiet_hours(at(13), "Asia/Kolkata", "12:00", "14:00")
    assert not in_quiet_hours(at(23), "Asia/Kolkata", "22:00", "22:00")  # same value = no quiet hours
    assert not in_quiet_hours(at(23), "Asia/Kolkata", "nonsense", "07:00")


async def test_quiet_hours_hold_normal_senders_but_not_vips(deps, fake_db, mailbox, clock, vips):
    clock.advance(hours=13)  # 23:00 IST
    add_email(mailbox, "N1", "Escalation at the plant", "Need your decision today.", "ops@acme.example")
    add_email(mailbox, "V1", "Covenant breach", "Please call urgently.", "rm@bigbank.example")
    await watch_once(deps, WatchState())
    by_id = {a["graph_id"]: a["delivery"] for a in await alerts(fake_db)}
    assert by_id == {"N1": "held_quiet_hours", "V1": "would_send"}


async def test_daily_cap(deps, fake_db, mailbox, clock, vips):
    deps.settings.alert_daily_cap = 2
    for i in (1, 2, 3):
        add_email(mailbox, f"N{i}", f"Escalation {i}", "Need your decision today.", "ops@acme.example",
                  minutes_ago=10 * i)
    await watch_once(deps, WatchState())
    by_id = {a["graph_id"]: a["delivery"] for a in await alerts(fake_db)}
    assert by_id == {"N3": "would_send", "N2": "would_send", "N1": "over_daily_cap"}  # the earliest emails win


# ---------- optional WhatsApp delivery (free text, window must be open) ----------

async def test_whatsapp_alert_when_window_open(deps, fake_db, wa_client, md_contact, clock, vips):
    deps.settings.alerts_whatsapp = True
    await fake_db[CONTACTS].update_one({"_id": md_contact["_id"]},
                                       {"$set": {"last_inbound_at": clock() - timedelta(hours=1)}})
    await watch_once(deps, day_back(clock))
    [sent] = wa_client.sent
    body = sent["interactive"]["body"]["text"]
    assert body.splitlines()[0] == "🚨 *Urgent email*" and "Deadline: today" in body and "PREVIEW" not in body
    assert sent["interactive"]["action"]["parameters"]["url"].startswith("https://outlook.office365.com/")
    [alert] = await alerts(fake_db)
    assert alert["delivery"] == "sent" and alert["wa_status"] == "accepted"


async def test_whatsapp_alert_blocked_when_window_closed(deps, fake_db, wa_client, md_contact, clock, vips):
    deps.settings.alerts_whatsapp = True  # md_contact has never written: window closed
    await watch_once(deps, day_back(clock))
    assert wa_client.sent == []
    [alert] = await alerts(fake_db)
    assert alert["delivery"] == "held_window" and alert["wa_status"] == "blocked_window_closed"


# ---------- watches: "tell me when Alex replies" ----------

async def open_window(fake_db, md_contact, clock, hours_ago: float = 1) -> dict:
    md_contact["last_inbound_at"] = clock() - timedelta(hours=hours_ago)
    await fake_db[CONTACTS].update_one({"_id": md_contact["_id"]},
                                       {"$set": {"last_inbound_at": md_contact["last_inbound_at"]}})
    return md_contact


async def test_watch_tool_then_matching_email_is_sent_at_once(deps, fake_db, mailbox, wa_client, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    state = WatchState(since=clock())
    out = await run_tool(deps, md_contact, ToolSession(), "watch_for_email",
                         {"sender": "Alex", "thread_ref": "", "note": "tell you when Alex replies", "days": 7})
    assert out.ok and "from alex" in out.content and "window is open" in out.content
    clock.advance(minutes=5)
    add_email(mailbox, "W1", "Re: Tender documents", "Attached as discussed.", "alex.k@vendor.example", "Alex Kumar",
              minutes_ago=2)
    add_email(mailbox, "W0", "Old mail", "From before he asked.", "alex.k@vendor.example", "Alex Kumar",
              minutes_ago=30)
    result = await watch_once(deps, state)
    assert result.new_alerts == 1  # W1 only: W0 arrived before the watch was made (and is outside the range)
    [sent] = wa_client.sent
    body = sent["interactive"]["body"]["text"]
    assert body.splitlines()[0] == "🔔 *The email you asked me to watch for*"
    assert "Re: Tender documents" in body and "You asked: tell you when Alex replies" in body
    alert = await fake_db[ALERTS].find_one({"graph_id": "W1"})
    assert alert["kind"] == "watch" and alert["delivery"] == "sent"
    # fires once: a second email from him makes no new alert
    clock.advance(minutes=5)
    add_email(mailbox, "W2", "Re: Tender documents", "One more thing.", "alex.k@vendor.example", "Alex Kumar",
              minutes_ago=1)
    assert (await watch_once(deps, state)).new_alerts == 0
    assert (await run_tool(deps, md_contact, ToolSession(), "list_watches", {})).summary == "0 active watches"


async def test_watch_ignores_cap_and_quiet_hours_and_urgent_setting(deps, fake_db, mailbox, wa_client, md_contact, clock, vips):
    deps.settings.alert_daily_cap = 0
    assert deps.settings.alerts_whatsapp is False  # urgent alerts are off; watch alerts still go out
    clock.advance(hours=13)  # 23:00 IST
    await open_window(fake_db, md_contact, clock)
    await watches.create_watch(deps, md_contact, "alex", "", "", "", 7)
    clock.advance(minutes=5)
    add_email(mailbox, "W1", "Newsletter", "Unsubscribe anytime.", "alex@news.example", "Alex", minutes_ago=1)
    await watch_once(deps, WatchState(since=clock() - timedelta(minutes=5)))
    alert = await fake_db[ALERTS].find_one({"graph_id": "W1"})
    assert alert["delivery"] == "sent" and alert["category"] == "promotional"
    assert "You asked: an email from alex" in wa_client.sent[0]["interactive"]["body"]["text"]


async def test_watch_hit_outside_window_is_held_then_shown_when_he_writes(deps, fake_db, mailbox, wa_client, md_contact,
                                                                          clock, vips):
    await watches.create_watch(deps, md_contact, "alex", "", "", "tell you when Alex replies", 7)
    clock.advance(minutes=5)
    add_email(mailbox, "W1", "Re: Tender", "Done.", "alex@vendor.example", "Alex Kumar", minutes_ago=1)
    await watch_once(deps, WatchState(since=clock() - timedelta(minutes=5)))  # window closed (never wrote)
    assert wa_client.sent == []
    assert (await fake_db[ALERTS].find_one({"graph_id": "W1"}))["delivery"] == "held_window"

    clock.advance(hours=30)  # next day he writes "ping"
    contact = await open_window(fake_db, md_contact, clock, hours_ago=0)
    msg = InboundMessage(wamid="wamid.X1", wa_from=contact["wa_id"], phone_number_id="1", timestamp=clock(),
                         kind="text", raw_type="text", text="ping")
    await handle_inbound(deps, contact, msg, "req-1")
    texts = [p["text"]["body"] if p["type"] == "text" else p["interactive"]["body"]["text"] for p in wa_client.sent]
    assert texts[0].startswith("While you were away, 1 email came in")
    assert texts[1].startswith("🔔") and texts[2] == "pong"
    assert (await fake_db[ALERTS].find_one({"graph_id": "W1"}))["delivery"] == "sent"
    # nothing is shown twice
    assert await deliver_held(deps, contact) == 0


async def test_thread_watch_matches_only_that_conversation(deps, fake_db, mailbox, md_contact, clock, vips):
    session = ToolSession()
    await run_tool(deps, md_contact, session, "find_emails", {"query": "priya", "days": 7})
    out = await run_tool(deps, md_contact, session, "watch_for_email",
                         {"sender": "", "thread_ref": email_ref("AAMk-E04"), "note": "", "days": 3})
    assert out.ok and "Call next week?" in out.content
    clock.advance(minutes=5)
    add_email(mailbox, "T1", "Something else", "Hello.", "priya.shah@partnerco.example", "Priya Shah", minutes_ago=2)
    add_email(mailbox, "T2", "Re: Call next week?", "Tuesday 3 pm.", "priya.shah@partnerco.example", "Priya Shah",
              minutes_ago=1)
    mailbox.items[-1]["conversationId"] = "C04"
    await watch_once(deps, WatchState(since=clock() - timedelta(minutes=5)))
    assert {a["graph_id"] for a in await alerts(fake_db) if a["kind"] == "watch"} == {"T2"}


async def test_watch_tool_validation_list_and_cancel(deps, fake_db, md_contact, clock):
    s = ToolSession()
    bad = await run_tool(deps, md_contact, s, "watch_for_email", {"sender": " ", "thread_ref": "", "note": "", "days": 7})
    assert not bad.ok
    bad = await run_tool(deps, md_contact, s, "watch_for_email", {"sender": "x", "thread_ref": "deadbeef", "note": "", "days": 7})
    assert not bad.ok and "deadbeef" in bad.content
    ok = await run_tool(deps, md_contact, s, "watch_for_email", {"sender": "BigBank", "thread_ref": "", "note": "n", "days": 999})
    assert ok.ok and "window is closed" in ok.content
    watch = await fake_db[WATCHES].find_one({})
    assert watch["expires_at"] - watch["created_at"] == timedelta(days=30)
    listed = await run_tool(deps, md_contact, s, "list_watches", {})
    assert '"number": 1' in listed.content and "from bigbank" in listed.content
    assert not (await run_tool(deps, md_contact, s, "cancel_watch", {"number": 2})).ok
    assert (await run_tool(deps, md_contact, s, "cancel_watch", {"number": 1})).ok
    assert await watches.active_watches(deps) == []


async def test_expired_watch_does_not_fire(deps, fake_db, mailbox, md_contact, clock, vips):
    await watches.create_watch(deps, md_contact, "alex", "", "", "", 1)
    clock.advance(days=2)
    add_email(mailbox, "W1", "Re: Tender", "Done.", "alex@vendor.example", "Alex Kumar", minutes_ago=1)
    assert (await watch_once(deps, WatchState(since=clock() - timedelta(minutes=5)))).new_alerts == 0


async def test_held_quiet_hours_urgent_alert_is_shown_when_he_writes(deps, fake_db, mailbox, wa_client, md_contact, clock, vips):
    deps.settings.alerts_whatsapp = True
    clock.advance(hours=13)  # 23:00 IST
    add_email(mailbox, "N1", "Escalation at the plant", "Need your decision today.", "ops@acme.example")
    await watch_once(deps, WatchState())
    assert wa_client.sent == []
    clock.advance(hours=9)
    contact = await open_window(fake_db, md_contact, clock, hours_ago=0)
    assert await deliver_held(deps, contact) == 1
    assert (await fake_db[ALERTS].find_one({"graph_id": "N1"}))["delivery"] == "sent"


# ---------- failures ----------

async def test_mailbox_failure_is_retried_next_time(deps, fake_db, mailbox, clock, vips):
    state = day_back(clock)
    since = state.since
    mailbox.fail_next = MailboxError("graph down")
    assert (await watch_once(deps, state)).ok is False and state.since == since
    assert (await watch_once(deps, state)).new_alerts == 1


async def test_ai_failure_keeps_the_range_open(deps, fake_db, classifier, clock, vips):
    state = day_back(clock)
    since = state.since
    classifier.fail_with = "timeout"
    result = await watch_once(deps, state)
    assert result.ok and result.new_alerts == 0 and state.since == since  # unsorted: look again
    classifier.fail_with = None
    clock.advance(minutes=5)
    assert (await watch_once(deps, state)).new_alerts == 1
    assert state.since == clock()


async def test_a_bug_does_not_kill_the_watcher(deps, clock):
    deps.mailbox = None  # AttributeError inside the check
    assert (await watch_once(deps, day_back(clock))).ok is False


# ---------- scripts/report_alerts.py ----------

async def test_report_alerts(deps, fake_db, clock, vips):
    await watch_once(deps, day_back(clock))
    start, end, label = report_alerts.parse_args([], clock(), "Asia/Kolkata")
    assert label == "2026-11-30 (IST)"
    rows = await report_alerts.fetch_alerts(fake_db, start, end)
    assert report_alerts.summary_line(rows) == "1 alert (would_send 1)"
    text = report_alerts.format_alert_row(rows[0], "Asia/Kolkata")
    assert "[urgent, would_send]" in text and "Escalation: delayed shipment" in text and "Deadline: today" in text
    start, end, label = report_alerts.parse_args(["--days", "7"], clock(), "Asia/Kolkata")
    assert end - start == timedelta(days=7) and label == "last 7 days"
