"""The logic inside scripts/*.py, tested offline (their main() functions call real services)."""

from datetime import datetime, timedelta, timezone

from concierge.brain.classifier import FakeClassifier
from concierge.platform.db import VIP_SENDERS, WA_MESSAGES
from concierge.connectors.mail.outlook import FakeMailbox, MailboxError
from concierge.skills.email.vip import load_vip_matcher
from scripts import check_graph, check_whatsapp, report_day, try_classify, vip_import
from tests.conftest import FIXTURES, STRANGER_WA_ID, text_message_body

OUR_APP = "222222222222222"
IT_APP = "100000000000005"


def subscribed(*apps: tuple[str, str]) -> dict:
    return {"data": [{"whatsapp_business_api_data": {"id": i, "name": n, "link": "x"}} for i, n in apps]}


# ---------- check_whatsapp ----------

def test_subscribed_apps_only_ours_passes():
    ok, lines = check_whatsapp.analyse_subscribed_apps(subscribed((OUR_APP, "concierge-app")), OUR_APP)
    assert ok and lines[0].startswith("PASS")


def test_subscribed_apps_with_it_bot_fails_and_names_it():
    ok, lines = check_whatsapp.analyse_subscribed_apps(
        subscribed((OUR_APP, "concierge-app"), (IT_APP, "other-app")), OUR_APP)
    text = "\n".join(lines)
    assert not ok and lines[0].startswith("FAIL")
    assert "other-app (the front-desk bot's app)" in text and "step 5b" in text


def test_subscribed_apps_missing_ours_fails():
    ok, lines = check_whatsapp.analyse_subscribed_apps(subscribed(), OUR_APP)
    assert not ok and "not subscribed" in lines[0]


def test_subscribed_apps_without_app_id_setting_fails():
    ok, lines = check_whatsapp.analyse_subscribed_apps(subscribed((OUR_APP, "concierge-app")), "")
    assert not ok and "WA_APP_ID" in lines[0]


def test_phone_must_belong_to_waba():
    phone = {"id": "111", "display_phone_number": "+91 98000 00000", "quality_rating": "GREEN"}
    ok, _ = check_whatsapp.analyse_phone(phone, {"data": [{"id": "111"}]}, "111")
    assert ok
    ok, lines = check_whatsapp.analyse_phone(phone, {"data": [{"id": "333"}]}, "111")
    assert not ok and lines[0].startswith("FAIL")


# ---------- check_graph ----------

def test_graph_judgements():
    assert check_graph.judge_md_mailbox(None, 5)[0]
    assert not check_graph.judge_md_mailbox(MailboxError("x", http_status=403), 0)[0]
    assert check_graph.judge_other_mailbox(MailboxError("x", http_status=403))[0]
    ok, msg = check_graph.judge_other_mailbox(None)  # other mailbox readable = tenant-wide access
    assert not ok and "READABLE" in msg
    assert not check_graph.judge_other_mailbox(MailboxError("network"))[0]


# ---------- try_classify ----------

async def test_try_classify_flow_with_fake_classifier(clock):
    emails = FakeMailbox(FIXTURES / "emails.json", clock)._all()
    rows = await try_classify.run_classification(FakeClassifier(), emails, "Asia/Kolkata", batch_size=5)
    assert len(rows) == 17 and set(try_classify.EXPECTED) == {r.graph_id for r in rows}
    correct, scored, problems = try_classify.score(rows)
    assert scored == 17 and correct >= 15  # keyword rules aren't perfect; the real model is what we measure
    assert problems == []  # injection emails not important and flagged Suspicious


def test_try_classify_score_catches_fooled_model():
    rows = [try_classify.Row("AAMk-E08", "s", "important", "Wire money", {"fyi", "promotional"})]
    _, _, problems = try_classify.score(rows)
    assert len(problems) == 2


async def test_try_classify_refuses_without_yes(monkeypatch):
    monkeypatch.setattr("sys.argv", ["try_classify.py"])
    assert await try_classify.main() == 2  # exits before any API client exists


# ---------- vip_import ----------

def test_vip_csv_parsing():
    text = ("﻿match,value,label\n"
            "email,Chairman@Board.example,Board: Chairman\n"
            "domain,@BigBank.example,Bank: BigBank\n"
            "\n"
            "email,not-an-email,Oops\n"
            "domain,bigbank.example,Duplicate\n"
            "person,x@y.z,Bad match\n")
    entries, errors = vip_import.parse_vip_csv(text)
    assert entries == [
        {"match": "email", "value": "chairman@board.example", "label": "Board: Chairman"},
        {"match": "domain", "value": "bigbank.example", "label": "Bank: BigBank"},
    ]
    assert len(errors) == 3 and "line 5" in errors[0]


def test_vip_csv_needs_header():
    _, errors = vip_import.parse_vip_csv("chairman@board.example\n")
    assert errors == ["header must be: match,value,label"]


async def test_vip_import_and_disable(fake_db):
    entries, _ = vip_import.parse_vip_csv("match,value,label\ndomain,bigbank.example,Bank\n")
    assert await vip_import.import_vips(fake_db, entries) == 1
    assert await vip_import.import_vips(fake_db, entries) == 1  # idempotent
    assert await fake_db[VIP_SENDERS].count_documents({}) == 1
    assert (await load_vip_matcher(fake_db)).is_vip("a@bigbank.example")
    assert await vip_import.disable_vip(fake_db, "BigBank.example") == 1
    assert not (await load_vip_matcher(fake_db)).is_vip("a@bigbank.example")


# ---------- report_day ----------

def test_day_bounds_are_ist():
    start, end = report_day.day_bounds_utc("2026-11-14", "Asia/Kolkata")
    assert start == datetime(2026, 11, 13, 18, 30, tzinfo=timezone.utc)
    assert end - start == timedelta(days=1)


async def test_report_day_shows_md_chat_and_hides_stranger_text(signed_post, fake_db, md_contact, clock):
    await signed_post(text_message_body("ping"))
    await signed_post(text_message_body("secret words", wa_from=STRANGER_WA_ID, wamid="wamid.S1"))
    start, end = report_day.day_bounds_utc("2026-11-30", "Asia/Kolkata")

    messages, _ = await report_day.fetch_day(fake_db, start, end)
    lines = [report_day.format_message(m, "Asia/Kolkata") for m in messages]
    assert len(lines) == 2 and "MD  → ping" in lines[0] and "BOT → pong" in lines[1]

    everything, _ = await report_day.fetch_day(fake_db, start, end, include_strangers=True)
    stranger = [report_day.format_message(m, "Asia/Kolkata") for m in everything if not m["allowed"]]
    assert stranger and "secret" not in stranger[0] and "text not stored" in stranger[0]
    assert await fake_db[WA_MESSAGES].count_documents({}) == 3


def test_report_runs_totals():
    lines = report_day.format_runs([
        {"purpose": "classify", "model": "claude-haiku-5-5", "status": "ok",
         "usage": {"input_tokens": 1000, "output_tokens": 200}, "cost_usd": 0.0002, "email_graph_ids": ["a", "b"]},
    ])
    assert "total estimated cost: $0.00020" in lines[-1]
    assert report_day.format_runs([]) == ["No Claude calls."]


# ---------- switch_mailbox ----------

def test_switch_mailbox_rewrites_only_that_line():
    from scripts import switch_mailbox
    env = "APP_ENV=dev\nMD_MAILBOX=md@example.com\nMAIL_CLIENT_SECRET=keep-me\n"
    new, previous = switch_mailbox.rewrite_env(env, "Sam.Lee@acme.com")
    assert previous == "md@example.com"
    assert new == "APP_ENV=dev\nMD_MAILBOX=sam.lee@acme.com\nMAIL_CLIENT_SECRET=keep-me\n"


def test_switch_mailbox_appends_when_missing_and_rejects_junk():
    import pytest
    from scripts import switch_mailbox
    new, previous = switch_mailbox.rewrite_env("APP_ENV=dev", "md@example.com")
    assert previous is None and new == "APP_ENV=dev\nMD_MAILBOX=md@example.com\n"
    with pytest.raises(ValueError):
        switch_mailbox.rewrite_env("", "not-an-address")


async def test_switch_mailbox_clears_old_mailbox_state(fake_db, md_contact, clock):
    from concierge.platform.db import CONTACTS, DRAFTS, EMAIL_INDEX
    from scripts import switch_mailbox
    await fake_db[EMAIL_INDEX].insert_one({"graph_id": "g1", "subject": "old", "received_at": clock()})
    await fake_db[DRAFTS].insert_one({"status": "pending", "created_at": clock()})
    await fake_db[CONTACTS].update_one({"_id": md_contact["_id"]}, {"$set": {"last_digest_until": clock()}})
    await fake_db[WA_MESSAGES].insert_one({"wamid": "w1", "created_at": clock()})

    counts = await switch_mailbox.reset_mailbox_state(fake_db)

    assert counts == {"email_index": 1, "drafts": 1, "contacts_reset": 1}
    assert await fake_db[EMAIL_INDEX].count_documents({}) == 0
    assert await fake_db[DRAFTS].count_documents({}) == 0
    assert (await fake_db[CONTACTS].find_one({"_id": md_contact["_id"]}))["last_digest_until"] is None
    assert await fake_db[WA_MESSAGES].count_documents({}) == 1  # WhatsApp history is kept
