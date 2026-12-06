"""Phase 0: sender.py refuses to send when it must not, and records why."""

from datetime import timedelta

from bson import ObjectId

from concierge.platform.db import WA_MESSAGES
from concierge.channels.whatsapp.client import WhatsAppError


async def test_open_window_sends(deps, wa_client, clock, md_contact):
    md_contact["last_inbound_at"] = clock() - timedelta(hours=1)
    result = await deps.sender.send_text(md_contact, "hello")
    assert result.ok and result.status == "accepted"
    assert len(wa_client.sent) == 1


async def test_closed_window_blocks_send(deps, wa_client, fake_db, clock, md_contact):
    md_contact["last_inbound_at"] = clock() - timedelta(hours=25)
    result = await deps.sender.send_text(md_contact, "hello")
    assert not result.ok and result.status == "blocked_window_closed"
    assert wa_client.sent == []
    row = await fake_db[WA_MESSAGES].find_one({"direction": "out"})
    assert row["status"] == "blocked_window_closed" and "wamid" not in row


async def test_safety_margin_closes_window_early(deps, wa_client, clock, md_contact):
    # 23h55m ago: Meta would still allow it, but our 10-minute margin says no.
    md_contact["last_inbound_at"] = clock() - timedelta(hours=23, minutes=55)
    result = await deps.sender.send_text(md_contact, "hello")
    assert result.status == "blocked_window_closed"
    assert wa_client.sent == []


async def test_never_messaged_means_window_closed(deps, wa_client, md_contact):
    md_contact["last_inbound_at"] = None
    result = await deps.sender.send_text(md_contact, "hello")
    assert result.status == "blocked_window_closed"
    assert wa_client.sent == []


async def test_non_md_contact_is_blocked_even_with_open_window(deps, wa_client, clock):
    admin = {"_id": ObjectId(), "roles": ["admin"], "wa_id": "919811111111", "active": True,
             "last_inbound_at": clock() - timedelta(minutes=5)}
    result = await deps.sender.send_text(admin, "hello")
    assert result.status == "blocked_not_allowed"
    assert wa_client.sent == []


async def test_templates_disabled_in_v1(deps, wa_client, clock, md_contact):
    md_contact["last_inbound_at"] = clock() - timedelta(minutes=5)
    result = await deps.sender.send_template(md_contact, "md_morning_digest", "en", ["84", "8"])
    assert result.status == "blocked_templates_disabled"
    assert wa_client.sent == []


async def test_meta_window_error_is_recorded_as_window_closed(deps, wa_client, fake_db, clock, md_contact):
    md_contact["last_inbound_at"] = clock() - timedelta(minutes=5)
    wa_client.fail_next = WhatsAppError("Re-engagement message", code=131047, http_status=400)
    result = await deps.sender.send_text(md_contact, "hello")
    assert result.status == "blocked_window_closed"
    row = await fake_db[WA_MESSAGES].find_one({"direction": "out"})
    assert row["error"]["code"] == 131047


async def test_send_failure_does_not_raise(deps, wa_client, fake_db, clock, md_contact):
    md_contact["last_inbound_at"] = clock() - timedelta(minutes=5)
    wa_client.fail_next = WhatsAppError("server error", code=1, http_status=500, retryable=True)
    result = await deps.sender.send_text(md_contact, "hello")
    assert not result.ok and result.status == "failed"
    assert (await fake_db[WA_MESSAGES].find_one({"direction": "out"}))["status"] == "failed"


async def test_link_button_payload_shape_and_limits(deps, wa_client, clock, md_contact):
    md_contact["last_inbound_at"] = clock() - timedelta(minutes=5)
    long_body = "x" * 2000
    await deps.sender.send_link_button(md_contact, long_body, "https://outlook.office365.com/owa/?ItemID=1",
                                       button_text="Open in Outlook please now", email_graph_id="AAMk1")
    payload = wa_client.sent[0]
    inter = payload["interactive"]
    assert payload["type"] == "interactive" and inter["type"] == "cta_url"
    assert len(inter["body"]["text"]) <= 1024
    assert len(inter["action"]["parameters"]["display_text"]) <= 20
    assert inter["action"]["parameters"]["url"].startswith("https://")
