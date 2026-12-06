"""Phase 0: the webhook only ever reacts to the MD, on OUR number, once per message."""

from datetime import timedelta

from concierge.platform.db import CONTACTS, WA_MESSAGES
from tests.conftest import (
    IT_BOT_PHONE_ID,
    MD_WA_ID,
    STRANGER_WA_ID,
    VERIFY_TOKEN,
    status_body,
    text_message_body,
)


def sent_texts(wa_client) -> list[str]:
    return [p["text"]["body"] for p in wa_client.sent if p["type"] == "text"]


# ---------- verify handshake ----------

async def test_verify_handshake_ok(http):
    r = await http.get("/webhook/whatsapp", params={
        "hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "12345"})
    assert r.status_code == 200
    assert r.text == "12345"


async def test_verify_handshake_wrong_token(http):
    r = await http.get("/webhook/whatsapp", params={
        "hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "12345"})
    assert r.status_code == 403


# ---------- MD ----------

async def test_md_ping_gets_pong(signed_post, wa_client, fake_db, md_contact):
    r = await signed_post(text_message_body("ping"))
    assert r.status_code == 200
    assert sent_texts(wa_client) == ["pong"]
    assert wa_client.sent[0]["to"] == MD_WA_ID

    inbound = await fake_db[WA_MESSAGES].find_one({"direction": "in"})
    assert inbound["allowed"] is True and inbound["status"] == "received"
    outbound = await fake_db[WA_MESSAGES].find_one({"direction": "out"})
    assert outbound["status"] == "accepted" and outbound["text"] == "pong"
    assert outbound["request_id"] == inbound["request_id"]  # one MD question -> linked replies

    contact = await fake_db[CONTACTS].find_one({"wa_id": MD_WA_ID})
    assert contact["last_inbound_at"] is not None  # the 24h window is now open


# ---------- stranger ----------

async def test_stranger_is_ignored_and_logged(signed_post, wa_client, fake_db, md_contact):
    r = await signed_post(text_message_body("my secret OTP is 4321", wa_from=STRANGER_WA_ID))
    assert r.status_code == 200
    assert wa_client.sent == []  # no reply to strangers, ever
    row = await fake_db[WA_MESSAGES].find_one({"wa_from": STRANGER_WA_ID})
    assert row["allowed"] is False and row["status"] == "ignored"


async def test_stranger_row_keeps_only_number_time_and_type(signed_post, fake_db, md_contact):
    await signed_post(text_message_body("my secret OTP is 4321", wa_from=STRANGER_WA_ID, wamid="wamid.STR1"))
    row = await fake_db[WA_MESSAGES].find_one({"wa_from": STRANGER_WA_ID})
    row.pop("_id")
    assert set(row) == {"wamid", "direction", "phone_number_id", "wa_from", "raw_type",
                        "meta_timestamp", "allowed", "created_at", "status", "tenant_id"}
    assert row["raw_type"] == "text" and row["meta_timestamp"] is not None
    assert "4321" not in str(row)  # the stranger's words are not stored anywhere


async def test_md_row_keeps_text(signed_post, fake_db, md_contact):
    await signed_post(text_message_body("ping"))
    row = await fake_db[WA_MESSAGES].find_one({"direction": "in"})
    assert row["text"] == "ping" and row["contact_id"] == md_contact["_id"]


async def test_inactive_md_is_treated_as_stranger(signed_post, wa_client, fake_db, md_contact):
    await fake_db[CONTACTS].update_one({"wa_id": MD_WA_ID}, {"$set": {"active": False}})
    await signed_post(text_message_body("ping"))
    assert wa_client.sent == []


# ---------- another phone number (safety net; concierge-app has only our number) ----------

async def test_event_for_other_phone_number_is_ignored(signed_post, wa_client, fake_db, md_contact):
    r = await signed_post(text_message_body("ping", phone_number_id=IT_BOT_PHONE_ID))
    assert r.status_code == 200
    assert wa_client.sent == []
    assert await fake_db[WA_MESSAGES].count_documents({}) == 0  # not even stored


async def test_status_for_other_phone_number_is_ignored(signed_post, fake_db, md_contact):
    await signed_post(status_body("wamid.ITBOT1", "delivered", phone_number_id=IT_BOT_PHONE_ID))
    assert await fake_db[WA_MESSAGES].count_documents({}) == 0


# ---------- duplicates ----------

async def test_duplicate_wamid_is_processed_once(signed_post, wa_client, fake_db, md_contact):
    body = text_message_body("ping", wamid="wamid.SAME")
    await signed_post(body)
    await signed_post(body)  # Meta retry of the same message
    assert sent_texts(wa_client) == ["pong"]
    assert await fake_db[WA_MESSAGES].count_documents({"direction": "in"}) == 1


# ---------- signature ----------

async def test_bad_signature_is_rejected(signed_post, wa_client, fake_db, md_contact):
    r = await signed_post(text_message_body("ping"), secret="not-the-app-secret")
    assert r.status_code == 401
    assert wa_client.sent == []
    assert await fake_db[WA_MESSAGES].count_documents({}) == 0


async def test_missing_signature_is_rejected(signed_post, wa_client, md_contact):
    r = await signed_post(text_message_body("ping"), signature="")
    assert r.status_code == 401
    assert wa_client.sent == []


# ---------- status updates for our own messages ----------

async def test_status_updates_move_forward_only(signed_post, fake_db, md_contact):
    await signed_post(text_message_body("ping"))
    out = await fake_db[WA_MESSAGES].find_one({"direction": "out"})
    wamid = out["wamid"]

    await signed_post(status_body(wamid, "read"))
    await signed_post(status_body(wamid, "delivered"))  # arrives late, must not go backwards
    out = await fake_db[WA_MESSAGES].find_one({"wamid": wamid})
    assert out["status"] == "read"
    assert [h["status"] for h in out["status_history"]] == ["accepted", "read", "delivered"]


async def test_failed_status_is_recorded(signed_post, fake_db, md_contact):
    await signed_post(text_message_body("ping"))
    wamid = (await fake_db[WA_MESSAGES].find_one({"direction": "out"}))["wamid"]
    await signed_post(status_body(wamid, "failed", errors=[{"code": 131026, "title": "Message undeliverable"}]))
    out = await fake_db[WA_MESSAGES].find_one({"wamid": wamid})
    assert out["status"] == "failed" and out["error"]["code"] == 131026


# ---------- non-text ----------

async def test_md_image_gets_polite_text_reply(signed_post, wa_client, md_contact):
    body = text_message_body("x")
    msg = body["entry"][0]["changes"][0]["value"]["messages"][0]
    msg["type"] = "image"
    del msg["text"]
    msg["image"] = {"id": "media1"}
    await signed_post(body)
    assert sent_texts(wa_client) == ["I can only read text messages for now."]


async def test_window_starts_at_message_time(signed_post, fake_db, clock, md_contact):
    sent_at = clock() - timedelta(minutes=5)
    await signed_post(text_message_body("ping", timestamp=sent_at))
    contact = await fake_db[CONTACTS].find_one({"wa_id": MD_WA_ID})
    assert abs((contact["last_inbound_at"] - sent_at).total_seconds()) < 1
