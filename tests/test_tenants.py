"""Many clients in one service: the registry, the per-client database view, routing and separation."""

from datetime import timedelta

import httpx
import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient
from pydantic import ValidationError

from concierge.channels.whatsapp.client import FakeWhatsAppClient
from concierge.main import create_app
from concierge.orchestrator.watcher import watch_all_once
from concierge.platform.db import ALERTS, CONTACTS, EMAIL_INDEX, TENANTS, VIP_SENDERS, WA_MESSAGES, ensure_indexes
from concierge.skills.email.alerts import WatchState
from concierge.tenants.registry import (Bots, Platform, create_tenant, first_client_slug, migrate_single_tenant,
                                    tenant_settings, update_tenant)
from concierge.tenants.scoped_db import ScopedDB
from scripts import tenants as tenants_script
from concierge.tenants.numbers import NumberRuleError
from scripts._client import pop_client
from tests.conftest import OUR_PHONE_ID, sign, text_message_body

import json

ALPHA_PHONE, SHARED_PHONE = OUR_PHONE_ID, "222222222222222"  # alpha is alone on the MD's number
ALPHA_OWNER, BETA_OWNER, GAMMA_OWNER = "919811111111", "919822222222", "919833333333"


@pytest.fixture
async def raw():
    db = AsyncMongoMockClient(tz_aware=True)["tenants_test"]
    await ensure_indexes(db)
    return db


@pytest.fixture
async def world(raw, settings, clock):
    """Three clients: alpha on its own number; beta and gamma share one number."""
    platform = Platform(settings=settings, db=raw, clock=clock)
    made = {}
    for slug, phone, owner in [("alpha", ALPHA_PHONE, ALPHA_OWNER), ("beta", SHARED_PHONE, BETA_OWNER),
                               ("gamma", SHARED_PHONE, GAMMA_OWNER)]:
        clock.advance(seconds=1)
        tenant = await create_tenant(raw, clock, slug, slug.title(), phone, f"{slug}@example.com")
        await ScopedDB(raw, tenant["_id"])[CONTACTS].insert_one(
            {"name": f"{slug} owner", "roles": ["md"], "wa_id": owner, "active": True, "last_inbound_at": None})
        made[slug] = tenant
    bots = Bots(platform)
    app = create_app()
    app.state.platform, app.state.bots = platform, bots
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        async def post(text, wa_from, phone, wamid):
            raw_body = json.dumps(text_message_body(text, wa_from=wa_from, phone_number_id=phone, wamid=wamid,
                                                    timestamp=clock())).encode()
            return await http.post("/webhook/whatsapp", content=raw_body,
                                   headers={"X-Hub-Signature-256": sign(raw_body)})
        yield {"raw": raw, "bots": bots, "post": post, "tenants": made, "wa": bots._shared}


def sent_to(world) -> list[tuple[str, str]]:
    wa: FakeWhatsAppClient | None = world["wa"].get("fake_wa")  # made when the first bot is built
    if wa is None:
        return []
    return [(p["to"], p["text"]["body"]) for p in wa.sent if p["type"] == "text"]


# ---------- the scoped database view ----------

async def test_scoped_db_stamps_and_filters(raw):
    a, b = ScopedDB(raw, ObjectId()), ScopedDB(raw, ObjectId())
    await a[CONTACTS].insert_one({"wa_id": "1", "name": "A"})
    await b[CONTACTS].insert_many([{"wa_id": "1", "name": "B"}, {"wa_id": "2", "name": "B2"}])  # same wa_id: allowed
    assert (await a[CONTACTS].find_one({"wa_id": "1"}))["name"] == "A"
    assert await a[CONTACTS].count_documents({}) == 1 and await b[CONTACTS].count_documents({}) == 2
    assert [d["name"] async for d in b[CONTACTS].find({}).sort("wa_id", 1)] == ["B", "B2"]
    await a[CONTACTS].update_many({}, {"$set": {"name": "changed"}})
    await a[VIP_SENDERS].update_one({"match": "domain", "value": "x.com"}, {"$set": {"active": True}}, upsert=True)
    assert await b[VIP_SENDERS].count_documents({}) == 0
    assert (await raw[VIP_SENDERS].find_one({}))["tenant_id"] == a.tenant_id  # upsert stamped the new row
    await a[CONTACTS].delete_many({})
    assert await raw[CONTACTS].count_documents({}) == 2 and await b[CONTACTS].count_documents({"name": "changed"}) == 0
    with pytest.raises(AttributeError):
        a[CONTACTS].aggregate  # a method without a tenant filter is not offered


# ---------- routing ----------

async def test_each_number_reaches_its_own_bot(world):
    await world["post"]("ping", ALPHA_OWNER, ALPHA_PHONE, "wamid.A1")
    assert sent_to(world) == [(ALPHA_OWNER, "pong")]
    alpha = ScopedDB(world["raw"], world["tenants"]["alpha"]["_id"])
    beta = ScopedDB(world["raw"], world["tenants"]["beta"]["_id"])
    assert await alpha[WA_MESSAGES].count_documents({}) == 2 and await beta[WA_MESSAGES].count_documents({}) == 0


async def test_an_owner_is_a_stranger_on_another_clients_number(world):
    await world["post"]("ping", BETA_OWNER, ALPHA_PHONE, "wamid.X1")
    assert sent_to(world) == []
    alpha = ScopedDB(world["raw"], world["tenants"]["alpha"]["_id"])
    row = await alpha[WA_MESSAGES].find_one({"wamid": "wamid.X1"})
    assert row["allowed"] is False and "text" not in row


async def test_shared_number_picks_the_bot_by_who_is_writing(world):
    await world["post"]("ping", GAMMA_OWNER, SHARED_PHONE, "wamid.G1")
    await world["post"]("ping", BETA_OWNER, SHARED_PHONE, "wamid.B1")
    assert sent_to(world) == [(GAMMA_OWNER, "pong"), (BETA_OWNER, "pong")]
    beta = ScopedDB(world["raw"], world["tenants"]["beta"]["_id"])
    gamma = ScopedDB(world["raw"], world["tenants"]["gamma"]["_id"])
    assert [r["wa_from"] async for r in gamma[WA_MESSAGES].find({"direction": "in"})] == [GAMMA_OWNER]
    assert [r["wa_from"] async for r in beta[WA_MESSAGES].find({"direction": "in"})] == [BETA_OWNER]
    # a stranger on the shared number: logged once (by the oldest client on it), never answered
    await world["post"]("hello", "919899999999", SHARED_PHONE, "wamid.S1")
    assert len(sent_to(world)) == 2
    assert await beta[WA_MESSAGES].count_documents({"allowed": False}) == 1


async def test_digest_data_stays_with_its_client(world):
    await world["post"]("what should I read today?", GAMMA_OWNER, SHARED_PHONE, "wamid.G2")
    gamma = ScopedDB(world["raw"], world["tenants"]["gamma"]["_id"])
    beta = ScopedDB(world["raw"], world["tenants"]["beta"]["_id"])
    assert await gamma[EMAIL_INDEX].count_documents({}) == 13
    assert await beta[EMAIL_INDEX].count_documents({}) == 0
    # the same mailbox contents for beta do not collide with gamma's rows (unique per client)
    await world["post"]("what should I read today?", BETA_OWNER, SHARED_PHONE, "wamid.B2")
    assert await beta[EMAIL_INDEX].count_documents({}) == 13
    assert await world["raw"][EMAIL_INDEX].count_documents({}) == 26


async def test_disabled_client_is_ignored_and_change_needs_no_restart(world, clock):
    clock.advance(seconds=5)
    await update_tenant(world["raw"], clock, "alpha", {"active": False})
    await world["post"]("ping", ALPHA_OWNER, ALPHA_PHONE, "wamid.A2")
    assert sent_to(world) == []
    clock.advance(seconds=5)
    await update_tenant(world["raw"], clock, "alpha", {"active": True, "wa_phone_number_id": "333"})
    await world["post"]("ping", ALPHA_OWNER, "333", "wamid.A3")
    assert sent_to(world) == [(ALPHA_OWNER, "pong")]


async def test_client_without_mailbox_says_so(world, clock):
    clock.advance(seconds=5)
    await update_tenant(world["raw"], clock, "alpha", {"mailboxes": []})
    await world["post"]("what should I read today?", ALPHA_OWNER, ALPHA_PHONE, "wamid.A4")
    assert sent_to(world)[0][1].startswith("No mailbox is connected")
    await world["post"]("ping", ALPHA_OWNER, ALPHA_PHONE, "wamid.A5")
    assert sent_to(world)[-1][1] == "pong"


# ---------- per-client settings and the background check ----------

def test_tenant_settings_overrides_only_what_is_allowed(settings):
    tenant = {"wa_phone_number_id": "777", "mailboxes": [{"provider": "outlook", "address": "a@b.com"}],
              "settings": {"timezone": "Europe/London", "alert_daily_cap": 2, "anthropic_api_key": "stolen",
                           "mongodb_uri": "elsewhere"}}
    s = tenant_settings(settings, tenant)
    assert (s.wa_phone_number_id, s.md_mailbox, s.timezone, s.alert_daily_cap) == ("777", "a@b.com", "Europe/London", 2)
    assert s.mongodb_uri == settings.mongodb_uri and s.anthropic_api_key == settings.anthropic_api_key
    assert s.wa_app_secret == settings.wa_app_secret
    with pytest.raises(ValidationError):
        tenant_settings(settings, {**tenant, "settings": {"alert_daily_cap": "lots"}})


async def test_watcher_checks_only_clients_that_switched_it_on(world, clock):
    clock.advance(seconds=5)
    await update_tenant(world["raw"], clock, "gamma", {"settings": {"inbox_watch_enabled": True}})
    states = {"gamma": WatchState(since=clock() - timedelta(hours=24))}
    assert await watch_all_once(world["bots"], states) == 1
    gamma = ScopedDB(world["raw"], world["tenants"]["gamma"]["_id"])
    assert await gamma[ALERTS].count_documents({}) >= 1
    assert await world["raw"][ALERTS].count_documents({"tenant_id": {"$ne": world["tenants"]["gamma"]["_id"]}}) == 0
    assert await world["raw"][EMAIL_INDEX].count_documents({"tenant_id": world["tenants"]["beta"]["_id"]}) == 0


# ---------- moving the single-bot data over ----------

async def test_migration_turns_the_env_bot_into_the_first_client(settings, clock):
    db = AsyncMongoMockClient(tz_aware=True)["old_single_bot"]
    await db[CONTACTS].create_index([("wa_id", 1)], unique=True, name="wa_id_unique")  # the old index
    await db[CONTACTS].insert_one({"wa_id": "919800000001", "roles": ["md"], "active": True})
    await db[EMAIL_INDEX].insert_many([{"graph_id": "G1"}, {"graph_id": "G2"}])
    await ensure_indexes(db)
    assert "wa_id_unique" not in await db[CONTACTS].index_information()
    tenant = await migrate_single_tenant(db, settings, clock)
    assert (tenant["slug"], tenant["wa_phone_number_id"]) == ("example", OUR_PHONE_ID)
    assert tenant["mailboxes"] == [{"provider": "outlook", "address": "md@example.com"}]
    view = ScopedDB(db, tenant["_id"])
    assert await view[CONTACTS].count_documents({}) == 1 and await view[EMAIL_INDEX].count_documents({}) == 2
    again = await migrate_single_tenant(db, settings, clock)  # safe to run on every start
    assert again["_id"] == tenant["_id"] and await db[TENANTS].count_documents({}) == 1


# ---------- scripts ----------

async def test_tenants_script_add_set_and_checks(raw, settings):
    with pytest.raises(NumberRuleError, match="EMPLOYEE_PHONE_NUMBER_ID is not set"):
        await tenants_script.add(raw, settings, "minerals", "Minerals Co", None, None)
    settings = settings.model_copy(update={"employee_phone_number_id": "555000000000001"})
    assert await tenants_script.add(raw, settings, "Minerals", "Minerals Co", None, "boss@minerals.example") == "minerals"
    tenant = await raw[TENANTS].find_one({"slug": "minerals"})
    assert tenant["wa_phone_number_id"] == "555000000000001"  # no --number: the employee number, never the MD's
    with pytest.raises(ValueError):
        await tenants_script.add(raw, settings, "minerals", "again", None, None)
    with pytest.raises(ValueError):
        await tenants_script.add(raw, settings, "Bad Slug!", "x", None, None)
    await tenants_script.set_value(raw, settings, "minerals", "watches_enabled", "true")
    await tenants_script.set_value(raw, settings, "minerals", "alert_daily_cap", "3")
    await tenants_script.set_value(raw, settings, "minerals", "mailbox", "md@minerals.example")
    tenant = await raw[TENANTS].find_one({"slug": "minerals"})
    assert tenant["settings"] == {"watches_enabled": True, "alert_daily_cap": 3}
    assert tenant["mailboxes"][0]["address"] == "md@minerals.example"
    with pytest.raises(ValueError):
        await tenants_script.set_value(raw, settings, "minerals", "anthropic_api_key", "x")
    with pytest.raises(ValidationError):
        await tenants_script.set_value(raw, settings, "minerals", "alert_daily_cap", "many")
    await tenants_script.unset_value(raw, "minerals", "alert_daily_cap")
    assert (await raw[TENANTS].find_one({"slug": "minerals"}))["settings"] == {"watches_enabled": True}
    await tenants_script.set_value(raw, settings, "minerals", "name", "Minerals Ltd")
    await tenants_script.set_value(raw, settings, "minerals", "slug", "minerals-co")
    assert (await raw[TENANTS].find_one({"slug": "minerals-co"}))["name"] == "Minerals Ltd"
    assert first_client_slug("sam.lee@acme.com") == "acme" and first_client_slug("") == "first-client"
    assert "minerals" in tenants_script.describe(tenant, 2) and "people: 2" in tenants_script.describe(tenant, 2)


def test_pop_client():
    assert pop_client(["list", "--client", "alpha"]) == (["list"], "alpha")
    assert pop_client(["add-md", "91", "Name"]) == (["add-md", "91", "Name"], None)
