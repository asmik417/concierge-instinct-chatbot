"""Phase 1: the digest pipeline with the fake mailbox + fake classifier.

Fixture inbox (tests/fixtures/emails.json), relative to "now" (Mon 30 Nov 2026, 10:00 IST):
  last 24h: 13 emails -> important 4 (2 VIP + E03 + E11), needs_reply 2, fyi 4, promotional 3
  last 3 days: 16 emails -> important 5, needs_reply 2, fyi 5, promotional 4
  E15 is 5 days old (never included in these ranges)
"""

import json
from datetime import timedelta

from concierge.platform.db import AGENT_RUNS, CONTACTS, DRAFTS, EMAIL_INDEX, VIP_SENDERS, WA_MESSAGES
from concierge.connectors.mail.outlook import MailboxError
from concierge.skills.email.digest import run_digest
from concierge.skills.email.time_range import TimeRange
from tests.conftest import FIXTURES, MD_WA_ID, text_message_body

VIP_IDS = {"AAMk-E01", "AAMk-E02"}


def last_days(clock, days: int, label: str) -> TimeRange:
    return TimeRange(clock() - timedelta(days=days), clock(), label)


async def open_window(fake_db, md_contact, clock):
    md_contact["last_inbound_at"] = clock() - timedelta(minutes=1)
    await fake_db[CONTACTS].update_one({"_id": md_contact["_id"]}, {"$set": {"last_inbound_at": md_contact["last_inbound_at"]}})


def texts(wa_client) -> list[str]:
    out = []
    for p in wa_client.sent:
        out.append(p["text"]["body"] if p["type"] == "text" else p["interactive"]["body"]["text"])
    return out


# ---------- counts ----------

async def test_summary_counts_last_24h(deps, wa_client, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    report = await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    assert report.total == 13
    assert report.counts == {"important": 4, "needs_reply": 2, "fyi": 4, "promotional": 3, "unsorted": 0}
    summary = wa_client.sent[0]["text"]["body"]
    assert summary.splitlines() == [
        "*Last 24 hours*: 13 emails",
        "🔴 Important 4",
        "🟠 Needs reply 2",
        "🟢 FYI 4",
        "⚪ Promotional 3",
        "Sending the 4 important ones now.",
    ]


async def test_summary_counts_last_3_days(deps, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    report = await run_digest(deps, md_contact, last_days(clock, 3, "Last 3 days"))
    assert report.total == 16
    assert report.counts == {"important": 5, "needs_reply": 2, "fyi": 5, "promotional": 4, "unsorted": 0}


async def test_empty_range(deps, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    report = await run_digest(deps, md_contact, TimeRange(clock() - timedelta(minutes=10), clock(), "Since you last checked"))
    assert report.total == 0
    assert texts(wa_client) == ["*Since you last checked*: 0 emails\nNothing new in your inbox."]


# ---------- important emails as link buttons ----------

async def test_each_important_email_is_its_own_link_button(deps, wa_client, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    buttons = [p for p in wa_client.sent if p["type"] == "interactive"]
    assert len(buttons) == 4
    # newest first: E01 (50 min), E03 (2h), E02 (3h), E11 (12h)
    urls = [b["interactive"]["action"]["parameters"]["url"] for b in buttons]
    assert [u.split("ItemID=")[1].split("&")[0] for u in urls] == ["AAMk-E01", "AAMk-E03", "AAMk-E02", "AAMk-E11"]
    for b in buttons:
        assert b["interactive"]["action"]["parameters"]["display_text"] == "Open in Outlook"
        assert b["to"] == MD_WA_ID
    first = buttons[0]["interactive"]["body"]["text"]
    assert first.splitlines()[:3] == ["⭐ VIP", "*Loan sanction letter - Term Loan III*", "From: A. Kumar (BigBank) <a.kumar@bigbank.example>"]
    shown = await fake_db[EMAIL_INDEX].count_documents({"shown_to_md_at": {"$ne": None}})
    assert shown == 4


async def test_important_without_https_link_is_sent_as_text(deps, wa_client, fake_db, md_contact, clock, classifier):
    await open_window(fake_db, md_contact, clock)
    classifier.forced["Photos from the plant visit"] = ("important", "Site photos")
    await run_digest(deps, md_contact, last_days(clock, 3, "Last 3 days"))
    plain = [p for p in wa_client.sent if p["type"] == "text" and "Photos from the plant visit" in p["text"]["body"]]
    assert len(plain) == 1


async def test_important_messages_are_capped(deps, wa_client, fake_db, md_contact, clock, settings, vips):
    settings.max_important_messages = 2
    await open_window(fake_db, md_contact, clock)
    await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    assert len([p for p in wa_client.sent if p["type"] == "interactive"]) == 2
    assert "Showing the 2 newest of 4 important emails." in wa_client.sent[0]["text"]["body"]


# ---------- VIP ----------

async def test_vip_is_important_and_never_sent_to_classifier(deps, classifier, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    # Make the "AI" call the VIP email promotional - VIP must still win (and AI must never see it).
    classifier.forced["Loan sanction letter - Term Loan III"] = ("promotional", "spam")
    await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    seen_ids = {e.graph_id for e in classifier.seen}
    assert seen_ids.isdisjoint(VIP_IDS)
    for gid in VIP_IDS:
        doc = await fake_db[EMAIL_INDEX].find_one({"graph_id": gid})
        assert doc["category"] == "important" and doc["category_source"] == "vip"


async def test_display_name_spoof_is_not_vip(deps, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    doc = await fake_db[EMAIL_INDEX].find_one({"graph_id": "AAMk-E10"})  # "Chairman" <...@gmail.com>
    assert doc["category_source"] == "ai" and doc["category"] != "important"


async def test_vip_added_later_overrides_cached_category(deps, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    assert (await fake_db[EMAIL_INDEX].find_one({"graph_id": "AAMk-E04"}))["category"] == "needs_reply"
    await fake_db[VIP_SENDERS].insert_one({"match": "domain", "value": "partnerco.example", "active": True})
    await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    doc = await fake_db[EMAIL_INDEX].find_one({"graph_id": "AAMk-E04"})
    assert doc["category"] == "important" and doc["category_source"] == "vip" and doc["ai_category"] == "needs_reply"


# ---------- caching ----------

async def test_cached_categories_are_not_reclassified(deps, classifier, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    first = await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    seen_after_first = len(classifier.seen)
    assert first.classified_now == 11  # 13 minus 2 VIPs

    second = await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    assert second.classified_now == 0
    assert len(classifier.seen) == seen_after_first  # nothing new sent to the AI
    assert second.counts == first.counts

    # widening the range only classifies the 3 new non-VIP emails
    third = await run_digest(deps, md_contact, last_days(clock, 3, "Last 3 days"))
    assert third.classified_now == 3


async def test_failed_classification_is_unsorted_then_retried(deps, classifier, wa_client, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    classifier.fail_with = "timeout"
    report = await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    assert report.counts["unsorted"] == 11 and report.counts["important"] == 2  # VIPs still work
    summary = wa_client.sent[0]["text"]["body"]
    assert "⚫ Not sorted 11" in summary and "AI sorting was unavailable" in summary

    classifier.fail_with = None
    retry = await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    assert retry.classified_now == 11 and retry.counts["unsorted"] == 0


async def test_batches_respect_batch_size(deps, classifier, settings, fake_db, md_contact, clock):
    settings.classify_batch_size = 5
    await open_window(fake_db, md_contact, clock)
    await run_digest(deps, md_contact, last_days(clock, 3, "Last 3 days"))
    assert classifier.calls == 4  # 16 emails, no VIPs seeded -> 5+5+5+1


# ---------- privacy ----------

async def test_no_body_preview_is_stored_anywhere(deps, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    await run_digest(deps, md_contact, last_days(clock, 3, "Last 3 days"))
    # every preview in the fixture starts with "PREVIEW-"; none may appear in any collection
    for name in await fake_db.list_collection_names():
        for doc in await fake_db[name].find({}).to_list(None):
            dumped = json.dumps(doc, default=str)
            assert "PREVIEW-" not in dumped, f"preview text leaked into {name}"
            assert "body_preview" not in dumped and "bodyPreview" not in dumped, f"preview field in {name}"


async def test_email_index_holds_metadata(deps, fake_db, md_contact, clock, vips):
    await open_window(fake_db, md_contact, clock)
    await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    doc = await fake_db[EMAIL_INDEX].find_one({"graph_id": "AAMk-E03"})
    assert doc["from_address"] == "finance@acme.example"
    assert doc["subject"] == "Vendor payment pending your approval"
    assert doc["web_link"].startswith("https://")
    assert doc["md_in_to"] is True
    assert doc["category"] == "important" and doc["prompt_version"] == "classify-v2"


# ---------- errors and bookkeeping ----------

async def test_mailbox_error_tells_md_and_stops(deps, mailbox, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    mailbox.fail_next = MailboxError("Graph returned HTTP 403")
    report = await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    assert report.mailbox_error
    assert texts(wa_client) == ["I can't reach your mailbox right now. Please try again in a few minutes."]


async def test_last_digest_until_is_saved(deps, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    contact = await fake_db[CONTACTS].find_one({"_id": md_contact["_id"]})
    assert contact["last_digest_until"] == clock()


async def test_closed_window_sends_nothing(deps, wa_client, fake_db, md_contact, clock, vips):
    md_contact["last_inbound_at"] = clock() - timedelta(hours=30)
    await run_digest(deps, md_contact, last_days(clock, 1, "Last 24 hours"))
    assert wa_client.sent == []
    blocked = await fake_db[WA_MESSAGES].count_documents({"status": "blocked_window_closed"})
    assert blocked == 5  # summary + 4 important, all blocked and logged


# ---------- end to end through the webhook ----------

async def test_end_to_end_md_asks_last_3_days(signed_post, wa_client, fake_db, md_contact, vips):
    r = await signed_post(text_message_body("emails from last 3 days"))
    assert r.status_code == 200
    assert wa_client.sent[0]["text"]["body"].startswith("*Last 3 days*: 16 emails")
    assert len([p for p in wa_client.sent if p["type"] == "interactive"]) == 5
    # every outbound row is tied to the MD's question by request_id
    inbound = await fake_db[WA_MESSAGES].find_one({"direction": "in"})
    outs = await fake_db[WA_MESSAGES].count_documents({"direction": "out", "request_id": inbound["request_id"]})
    assert outs == 6
    assert await fake_db[DRAFTS].count_documents({}) == 0
    assert await fake_db[AGENT_RUNS].count_documents({}) == 0  # fake classifier makes no Claude calls


async def test_fixture_file_is_valid():
    items = json.loads((FIXTURES / "emails.json").read_text())
    assert len({i["id"] for i in items}) == len(items) == 17
