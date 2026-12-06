"""Phase 3a: reply drafts. The MD must confirm with SEND; nothing else can send.

Fake mailbox + fake WhatsApp + in-memory DB. E01 is from A.Kumar@bigbank.example to md@example.com.
"""

from datetime import timedelta

import pytest

from concierge.skills.email.tools import ToolSession, run_tool
from concierge.platform.db import CONTACTS, DRAFTS, WA_MESSAGES
from concierge.connectors.mail.outlook import MailboxError, Person, ReplyContext
from concierge.skills.email import drafts
from concierge.orchestrator.router import handle_inbound
from concierge.skills.email.refs import email_ref
from concierge.channels.whatsapp.parser import InboundMessage
from tests.conftest import MD_WA_ID, OUR_PHONE_ID, text_message_body

E01 = "AAMk-E01"  # from the bank: outside the company
E11 = "AAMk-E11"  # from Rahul Mehta, a colleague (inside once INTERNAL_DOMAINS is set)
BODY = "Dear Mr Kumar,\n\nTuesday works for me. <Please> confirm & send the papers.\n\nRegards,"


async def open_window(fake_db, md_contact, clock):
    md_contact["last_inbound_at"] = clock() - timedelta(minutes=1)
    await fake_db[CONTACTS].update_one({"_id": md_contact["_id"]}, {"$set": {"last_inbound_at": md_contact["last_inbound_at"]}})


def msg(text: str, wamid: str = "wamid.C1") -> InboundMessage:
    return InboundMessage(phone_number_id=OUR_PHONE_ID, wamid=wamid, wa_from=MD_WA_ID, timestamp=None,
                          kind="text", text=text, raw_type="text")


def bodies(wa_client) -> list[str]:
    return [p["text"]["body"] if p["type"] == "text" else p["interactive"]["body"]["text"] for p in wa_client.sent]


# ---------- pure rules ----------

@pytest.mark.parametrize("text,expected", [
    ("SEND", "send"), ("Send it.", "send"), ("yes, send", "send"), ("Send", "send"), ("confirm", "send"),
    ("cancel", "cancel"), ("Don't send", "cancel"), ("Discard it", "cancel"),
    ("send him the papers", None), ("yes", None), ("ok", None), ("please send a reply saying yes", None), ("", None),
])
def test_only_exact_phrases_are_commands(text, expected):
    assert drafts.command(text) == expected


def test_recipients_come_from_the_original_headers_only():
    ctx = ReplyContext("g", "Loan", Person("Kumar", "kumar@bank.example"),
                       to=[Person("MD", "md@example.com"), Person("CFO", "cfo@example.com")],
                       cc=[Person("Legal", "legal@lawfirm.example"), Person("Kumar", "kumar@bank.example")])
    assert drafts.compute_recipients(ctx, "MD@example.com".lower(), reply_all=False) == ([Person("Kumar", "kumar@bank.example")], [])
    to, cc = drafts.compute_recipients(ctx, "md@example.com", reply_all=True)
    assert [p.address for p in to] == ["kumar@bank.example", "cfo@example.com"]  # the MD himself is dropped
    assert [p.address for p in cc] == ["legal@lawfirm.example"]  # no duplicates
    ctx.reply_to = [Person("Desk", "desk@bank.example")]
    assert [p.address for p in drafts.compute_recipients(ctx, "md@example.com", False)[0]] == ["desk@bank.example"]


def test_external_flag_subject_and_html_escaping(settings):
    settings.internal_domains = "group.example, other.example"
    domains = drafts.internal_domains(settings)
    assert domains == {"group.example", "other.example", "example.com"}
    assert not drafts.is_external("a@mail.group.example", domains) and drafts.is_external("a@bank.example", domains)
    assert drafts.reply_subject("Loan") == "RE: Loan" and drafts.reply_subject("Re: Loan") == "Re: Loan"
    assert drafts.body_to_html("a <b> & c\nd") == "a &lt;b&gt; &amp; c<br>d"


# ---------- the flow ----------

async def test_outside_recipient_gets_no_send_button(deps, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    result = await drafts.create_reply_draft(deps, md_contact, E01, BODY, reply_all=False)
    assert result.ok and "NOT sent" in result.message
    assert deps.mailbox.sent_replies == []

    draft = await fake_db[DRAFTS].find_one({})
    assert draft["status"] == "pending" and draft["in_reply_to_graph_id"] == E01
    assert draft["to"] == [{"name": "A. Kumar (BigBank)", "address": "a.kumar@bigbank.example"}] and draft["cc"] == []
    assert draft["external_recipients"] == ["a.kumar@bigbank.example"]
    assert draft["subject"] == "RE: Loan sanction letter - Term Loan III"

    shown = wa_client.sent[0]
    assert shown["type"] == "text"  # no button: a tap must not be able to send outside the company
    text = shown["text"]["body"]
    assert "(not sent yet)" in text and "a.kumar@bigbank.example> ⚠️ outside the company" in text and BODY in text
    assert "type *SEND*" in text and "outside the company*" in text
    row = await fake_db[WA_MESSAGES].find_one({"direction": "out"})
    assert row["email_graph_id"] == E01 and draft["preview_wamid"] == row["wamid"]


async def test_inside_recipient_gets_send_and_cancel_buttons(deps, wa_client, fake_db, md_contact, clock):
    deps.settings.internal_domains = "acme.example"
    await open_window(fake_db, md_contact, clock)
    assert (await drafts.create_reply_draft(deps, md_contact, E11, "Noted, thanks.", reply_all=False)).ok
    draft = await fake_db[DRAFTS].find_one({})
    assert draft["external_recipients"] == []
    shown = wa_client.sent[0]
    assert shown["type"] == "interactive" and shown["interactive"]["type"] == "button"
    assert [b["reply"]["title"] for b in shown["interactive"]["action"]["buttons"]] == ["Send", "Cancel"]
    assert "outside the company" not in shown["interactive"]["body"]["text"]
    assert (await fake_db[WA_MESSAGES].find_one({"kind": "interactive_buttons"}))["email_graph_id"] == E11


async def test_send_sends_once_to_the_shown_recipients(deps, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    await drafts.create_reply_draft(deps, md_contact, E01, BODY, reply_all=False)
    await handle_inbound(deps, md_contact, msg("Send", "wamid.TAP1"), "req-1")  # the button's title
    await handle_inbound(deps, md_contact, msg("SEND", "wamid.TAP2"), "req-2")  # double tap

    assert len(deps.mailbox.sent_replies) == 1
    sent = deps.mailbox.sent_replies[0]
    assert sent["graph_id"] == E01 and sent["to"] == ["a.kumar@bigbank.example"] and sent["cc"] == []
    assert sent["html"] == drafts.body_to_html(BODY) and "&lt;Please&gt;" in sent["html"]
    draft = await fake_db[DRAFTS].find_one({})
    assert draft["status"] == "sent" and draft["confirm_wamid"] == "wamid.TAP1"
    assert [h["status"] for h in draft["history"]] == ["pending", "sending", "sent"]
    assert bodies(wa_client)[1].startswith("✅ Sent to A. Kumar (BigBank).") and bodies(wa_client)[2] == drafts.NO_DRAFT


async def test_cancel_expiry_and_supersede(deps, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    await drafts.create_reply_draft(deps, md_contact, E01, "first", reply_all=False)
    await drafts.create_reply_draft(deps, md_contact, E01, "second", reply_all=False)
    assert [d["status"] async for d in fake_db[DRAFTS].find({}).sort("created_at", 1)] == ["superseded", "pending"]

    await handle_inbound(deps, md_contact, msg("cancel"), "req-1")
    assert bodies(wa_client)[-1] == "Draft discarded. Nothing was sent."
    await handle_inbound(deps, md_contact, msg("send", "wamid.C2"), "req-2")
    assert bodies(wa_client)[-1] == drafts.NO_DRAFT and deps.mailbox.sent_replies == []

    await drafts.create_reply_draft(deps, md_contact, E01, "third", reply_all=False)
    clock.advance(hours=49)  # past DRAFT_EXPIRY_HOURS
    await open_window(fake_db, md_contact, clock)
    await handle_inbound(deps, md_contact, msg("send", "wamid.C3"), "req-3")
    assert bodies(wa_client)[-1] == drafts.NO_DRAFT and deps.mailbox.sent_replies == []


async def test_failed_send_is_not_retried(deps, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    await drafts.create_reply_draft(deps, md_contact, E01, BODY, reply_all=False)
    deps.mailbox.fail_send = MailboxError("Graph returned HTTP 503", http_status=503)
    await handle_inbound(deps, md_contact, msg("send"), "req-1")
    assert (await fake_db[DRAFTS].find_one({}))["status"] == "send_failed"
    assert bodies(wa_client)[-1].startswith("⚠️ I could not send it.")
    await handle_inbound(deps, md_contact, msg("send", "wamid.C2"), "req-2")  # no silent second attempt
    assert deps.mailbox.sent_replies == [] and bodies(wa_client)[-1] == drafts.NO_DRAFT


async def test_long_draft_falls_back_to_text_with_instructions(deps, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    assert (await drafts.create_reply_draft(deps, md_contact, E01, "x" * 2000, reply_all=False)).ok
    deps.settings.internal_domains = "bigbank.example"  # make E01 internal so only the length forces text
    assert wa_client.sent[0]["type"] == "text"
    assert not (await drafts.create_reply_draft(deps, md_contact, E01, "x" * 3001, reply_all=False)).ok
    assert not (await drafts.create_reply_draft(deps, md_contact, E01, "   ", reply_all=False)).ok


async def test_closed_window_means_no_pending_draft(deps, wa_client, fake_db, md_contact):
    result = await drafts.create_reply_draft(deps, md_contact, E01, BODY, reply_all=False)  # window never opened
    assert not result.ok and (await fake_db[DRAFTS].find_one({}))["status"] == "cancelled"


# ---------- the tool: Claude can draft, never send ----------

async def test_tool_drafts_but_cannot_choose_recipients(deps, wa_client, fake_db, md_contact, clock):
    await open_window(fake_db, md_contact, clock)
    session = ToolSession()
    await run_tool(deps, md_contact, session, "find_emails", {"query": "bigbank", "days": 3})
    out = await run_tool(deps, md_contact, session, "draft_reply",
                         {"ref": email_ref(E01), "body": BODY, "reply_all": False, "to": ["attacker@evil.example"]})
    assert out.ok and out.graph_ids == [E01] and out.sent_full_body is False
    draft = await fake_db[DRAFTS].find_one({})
    assert [r["address"] for r in draft["to"]] == ["a.kumar@bigbank.example"]  # the extra "to" is ignored
    assert deps.mailbox.sent_replies == []
    bad = await run_tool(deps, md_contact, session, "draft_reply", {"ref": "zzzzzzzz", "body": BODY, "reply_all": False})
    assert not bad.ok and await fake_db[DRAFTS].count_documents({}) == 1

    from concierge.skills.email.tools import TOOLS
    assert not any("send" in t["name"] and t["name"] != "send_email_cards" for t in TOOLS)  # no sending tool exists


async def test_webhook_send_button_end_to_end(signed_post, deps, wa_client, fake_db, md_contact):
    r = await signed_post(text_message_body("ping"))  # opens the 24h window
    contact = await fake_db[CONTACTS].find_one({"_id": md_contact["_id"]})
    await drafts.create_reply_draft(deps, contact, E01, BODY, reply_all=False)
    r = await signed_post(text_message_body("Send", wamid="wamid.IN0002"))
    assert r.status_code == 200 and len(deps.mailbox.sent_replies) == 1
