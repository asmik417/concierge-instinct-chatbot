"""Two numbers, two purposes: the MD's number is for the MD alone; employees live on the front-desk bot's
number and reach us only through the local bridge (docs/ARCHITECTURE.md, tenants/numbers.py)."""

import json

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient
from pydantic import SecretStr

from concierge.channels.whatsapp.client import (BridgeWhatsAppClient, FakeWhatsAppClient, WhatsAppCloudClient,
                                            WhatsAppError)
from concierge.main import create_app
from concierge.platform.config import Settings
from concierge.platform.db import CONTACTS, TENANTS, WA_MESSAGES, ensure_indexes
from concierge.tenants import onboarding
from concierge.tenants.numbers import NumberRuleError, check_placement, employee_number
from concierge.tenants.registry import Bots, Platform, build_bot, create_tenant
from concierge.tenants.scoped_db import ScopedDB
from scripts import tenants as tenants_script
from tests.conftest import APP_SECRET, OUR_PHONE_ID, sign, text_message_body

MD_PHONE, EMP_PHONE = OUR_PHONE_ID, "555000000000001"
MD_WA, EMP_WA = "919800000001", "919811100001"
SECRET = "s" * 40
GOOD = {"X-Concierge-Secret": SECRET}


def make_settings(**over) -> Settings:
    values = dict(_env_file=None, app_env="dev", use_fakes=True, mongodb_uri=SecretStr("mongodb://fake"),
                  wa_phone_number_id=MD_PHONE, wa_access_token=SecretStr("md-number-token"),
                  wa_app_secret=SecretStr(APP_SECRET), wa_verify_token=SecretStr("test-verify-token-123"),
                  employee_phone_number_id=EMP_PHONE, bridge_send_url="http://127.0.0.1:8000/internal/wa/send",
                  internal_api_secret=SecretStr(SECRET))
    values.update(over)
    return Settings(**values)


@pytest.fixture
async def world(clock):
    raw = AsyncMongoMockClient(tz_aware=True)["bridge_test"]
    await ensure_indexes(raw)
    platform = Platform(settings=make_settings(), db=raw, clock=clock)
    md = await create_tenant(raw, clock, "md", "The MD", MD_PHONE, "md@acme.com")
    await ScopedDB(raw, md["_id"])[CONTACTS].insert_one(
        {"name": "MD", "roles": ["md"], "wa_id": MD_WA, "active": True, "last_inbound_at": None})
    clock.advance(seconds=1)
    emp = await create_tenant(raw, clock, "emp", "Employee", EMP_PHONE, "emp@acme.com")
    await ScopedDB(raw, emp["_id"])[CONTACTS].insert_one(
        {"name": "Emp", "roles": ["md"], "wa_id": EMP_WA, "active": True, "last_inbound_at": None})
    bots = Bots(platform)
    app = create_app()
    app.state.platform, app.state.bots = platform, bots
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://concierge.test") as http:
        async def bridge(text, wa_from, wamid, **extra):
            return await http.post("/internal/wa/inbound", headers=GOOD, json={
                "from": wa_from, "id": wamid, "timestamp": int(clock().timestamp()), "type": "text", "text": text, **extra})

        async def meta(text, wa_from, phone, wamid):
            body = json.dumps(text_message_body(text, wa_from=wa_from, phone_number_id=phone, wamid=wamid,
                                                timestamp=clock())).encode()
            return await http.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": sign(body)})

        def sent():
            wa = bots._shared.get("fake_wa")
            return [(p["to"], p["text"]["body"]) for p in (wa.sent if wa else []) if p["type"] == "text"]

        yield {"raw": raw, "platform": platform, "bots": bots, "app": app, "http": http, "bridge": bridge,
               "meta": meta, "sent": sent, "md": md, "emp": emp}


# ---------- the rule: the MD's number is for the MD alone ----------

async def test_nobody_else_can_be_placed_on_the_mds_number(world, clock):
    raw, settings = world["raw"], world["platform"].settings
    with pytest.raises(NumberRuleError, match="MD's number"):
        await check_placement(raw, settings, MD_PHONE)
    with pytest.raises(NumberRuleError, match="MD's number"):
        await tenants_script.add(raw, settings, "sneaky", "Sneaky", MD_PHONE, None)
    with pytest.raises(NumberRuleError, match="MD's number"):
        await tenants_script.set_value(raw, settings, "emp", "number", MD_PHONE)
    await check_placement(raw, settings, MD_PHONE, moving_slug="md")  # the MD's own account may stay
    await check_placement(raw, settings, EMP_PHONE)  # the employee number takes any number of accounts
    assert await raw[TENANTS].count_documents({"wa_phone_number_id": MD_PHONE}) == 1


async def test_invited_employees_always_land_on_the_employee_number(world, clock):
    await onboarding.create_org(world["raw"], clock, "acme", "Acme Energy", ["acme.com"])
    tenant = await onboarding.invite(world["platform"], "acme", "919811100002", "ravi@acme.com", "Ravi")
    assert tenant["wa_phone_number_id"] == EMP_PHONE
    # an org pointed at the MD's number by mistake is still refused
    await world["raw"]["orgs"].update_one({"slug": "acme"}, {"$set": {"wa_phone_number_id": MD_PHONE}})
    with pytest.raises(NumberRuleError, match="MD's number"):
        await onboarding.invite(world["platform"], "acme", "919811100003", "asha@acme.com", "Asha")


def test_employee_number_must_be_set_and_different():
    with pytest.raises(NumberRuleError, match="not set"):
        employee_number(make_settings(employee_phone_number_id=""))
    with pytest.raises(NumberRuleError, match="MD's number"):
        employee_number(make_settings(employee_phone_number_id=MD_PHONE))
    assert employee_number(make_settings()) == EMP_PHONE


async def test_if_the_database_ever_holds_two_accounts_on_the_md_number_only_the_first_is_served(world, clock):
    clock.advance(seconds=1)
    rogue = await create_tenant(world["raw"], clock, "rogue", "Rogue", MD_PHONE, "x@acme.com")  # bypasses the checks
    await ScopedDB(world["raw"], rogue["_id"])[CONTACTS].insert_one(
        {"name": "Rogue", "roles": ["md"], "wa_id": "919877777777", "active": True, "last_inbound_at": None})
    await world["meta"]("ping", "919877777777", MD_PHONE, "wamid.R1")
    assert world["sent"]() == []  # the rogue account's owner is a stranger on the MD's number
    await world["meta"]("ping", MD_WA, MD_PHONE, "wamid.M1")
    assert world["sent"]() == [(MD_WA, "pong")]


# ---------- the two ways in ----------

async def test_md_arrives_from_meta_employee_arrives_from_the_it_bot(world):
    await world["meta"]("ping", MD_WA, MD_PHONE, "wamid.M1")
    resp = await world["bridge"]("ping", EMP_WA, "wamid.E1")
    assert resp.json() == {"status": "accepted"}
    assert world["sent"]() == [(MD_WA, "pong"), (EMP_WA, "pong")]
    emp = ScopedDB(world["raw"], world["emp"]["_id"])
    row = await emp[WA_MESSAGES].find_one({"wamid": "wamid.E1"})
    assert row["phone_number_id"] == EMP_PHONE and row["text"] == "ping"
    assert await ScopedDB(world["raw"], world["md"]["_id"])[WA_MESSAGES].count_documents({"wamid": "wamid.E1"}) == 0


async def test_the_bridge_cannot_reach_the_mds_account(world):
    resp = await world["bridge"]("what should I read today?", MD_WA, "wamid.X1")  # the MD's own number, via the front-desk bot
    assert resp.json() == {"status": "not_connected"} and world["sent"]() == []
    assert await ScopedDB(world["raw"], world["md"]["_id"])[WA_MESSAGES].count_documents({}) == 0


async def test_meta_events_for_the_employee_number_are_ignored(world):
    await world["meta"]("ping", EMP_WA, EMP_PHONE, "wamid.E9")  # would be a double delivery
    assert world["sent"]() == []
    assert await world["raw"][WA_MESSAGES].count_documents({}) == 0


async def test_bridge_tells_the_it_bot_who_has_no_concierge_and_drops_repeats(world):
    assert (await world["bridge"]("hello", "919899999999", "wamid.S1")).json() == {"status": "not_connected"}
    assert (await world["bridge"]("ping", EMP_WA, "wamid.E1")).json() == {"status": "accepted"}
    assert (await world["bridge"]("ping", EMP_WA, "wamid.E1")).json() == {"status": "duplicate"}
    assert world["sent"]() == [(EMP_WA, "pong")]
    await ScopedDB(world["raw"], world["emp"]["_id"])[CONTACTS].update_one({"wa_id": EMP_WA}, {"$set": {"active": False}})
    assert (await world["bridge"]("ping", EMP_WA, "wamid.E2")).json() == {"status": "not_connected"}


async def test_bridge_is_closed_to_the_outside_and_to_wrong_secrets(world):
    body = {"from": EMP_WA, "id": "wamid.E1", "type": "text", "text": "ping"}
    for path in ("/internal/wa/inbound", "/internal/wa/status", "/internal/invite"):
        assert (await world["http"].post(path, json=body)).status_code == 403
        assert (await world["http"].post(path, json=body, headers={"X-Concierge-Secret": "x" * 40})).status_code == 403
        outside = httpx.ASGITransport(app=world["app"], client=("203.0.113.9", 5555))  # came through the web server
        async with httpx.AsyncClient(transport=outside, base_url="https://concierge.test") as c:
            assert (await c.post(path, json=body, headers=GOOD)).status_code == 404
    assert (await world["http"].post("/internal/wa/inbound", headers=GOOD, json={"text": "no sender"})).status_code == 400
    assert (await world["http"].post("/internal/wa/inbound", headers=GOOD, content=b"junk")).status_code == 400
    world["platform"].settings.internal_api_secret = SecretStr("")  # switched off
    assert (await world["http"].post("/internal/wa/inbound", json=body, headers=GOOD)).status_code == 404
    assert world["sent"]() == []


async def test_delivery_status_from_the_it_bot_updates_our_row(world):
    await world["bridge"]("ping", EMP_WA, "wamid.E1")
    emp = ScopedDB(world["raw"], world["emp"]["_id"])
    out = await emp[WA_MESSAGES].find_one({"direction": "out"})
    resp = await world["http"].post("/internal/wa/status", headers=GOOD,
                                    json={"id": out["wamid"], "status": "delivered", "timestamp": 1796011200})
    assert resp.json() == {"status": "ok"}
    assert (await emp[WA_MESSAGES].find_one({"wamid": out["wamid"]}))["status"] == "delivered"


async def test_quoted_reply_context_is_kept(world):
    await world["bridge"]("ping", EMP_WA, "wamid.E1", context_id="wamid.OURS")
    row = await ScopedDB(world["raw"], world["emp"]["_id"])[WA_MESSAGES].find_one({"wamid": "wamid.E1"})
    assert row["context_wamid"] == "wamid.OURS"


# ---------- sending on the employee number goes through the front-desk bot ----------

def test_each_number_gets_its_own_way_of_sending(world):
    platform = Platform(settings=make_settings(use_fakes=False, ms_tenant_id="t", mail_client_id="c",
                                               mail_client_secret=SecretStr("s" * 10),
                                               anthropic_api_key=SecretStr("k" * 10)),
                        db=world["raw"], clock=world["platform"].clock)
    md_bot, emp_bot = build_bot(platform, world["md"], {}), build_bot(platform, world["emp"], {})
    assert isinstance(md_bot.sender.client, WhatsAppCloudClient) and MD_PHONE in md_bot.sender.client.url
    assert isinstance(emp_bot.sender.client, BridgeWhatsAppClient)
    assert not isinstance(emp_bot.sender.client, (WhatsAppCloudClient, FakeWhatsAppClient))


async def test_bridge_client_posts_to_the_it_bot_on_this_machine_only():
    seen = {}

    def it_bot(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), secret=request.headers.get("X-Concierge-Secret"), body=json.loads(request.content))
        return httpx.Response(200, json={"wamid": "wamid.FROM-IT-BOT"})

    payload = {"messaging_product": "whatsapp", "to": EMP_WA, "type": "text", "text": {"body": "hi"}}
    client = BridgeWhatsAppClient(make_settings(), transport=httpx.MockTransport(it_bot))
    assert await client.post_message(payload) == "wamid.FROM-IT-BOT"
    assert seen == {"url": "http://127.0.0.1:8000/internal/wa/send", "secret": SECRET, "body": payload}

    for bad in dict(bridge_send_url="https://evil.example/send"), dict(bridge_send_url=""), \
            dict(bridge_send_url="http://10.0.0.5:8000/send"), dict(internal_api_secret=SecretStr("short")):
        seen.clear()
        with pytest.raises(WhatsAppError, match="not configured"):
            await BridgeWhatsAppClient(make_settings(**bad), transport=httpx.MockTransport(it_bot)).post_message(payload)
        assert seen == {}  # nothing left this machine


async def test_bridge_client_reports_refusals_and_outages():
    closed = httpx.MockTransport(lambda r: httpx.Response(400, json={"code": 131047, "error": "window closed"}))
    with pytest.raises(WhatsAppError) as err:
        await BridgeWhatsAppClient(make_settings(), transport=closed).post_message({})
    assert err.value.code == 131047 and err.value.retryable is False

    def down(request):
        raise httpx.ConnectError("refused")
    with pytest.raises(WhatsAppError) as err:
        await BridgeWhatsAppClient(make_settings(), transport=httpx.MockTransport(down)).post_message({})
    assert err.value.retryable is True
    no_id = httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True}))
    with pytest.raises(WhatsAppError):
        await BridgeWhatsAppClient(make_settings(), transport=no_id).post_message({})
