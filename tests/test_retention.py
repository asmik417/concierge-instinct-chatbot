"""1-year retention: TTL indexes on wa_messages and email_index.

MongoDB deletes expired documents itself (a background task about once a minute).
The in-memory fake doesn't run that task, so we test what we control:
the indexes exist with the right field and lifetime, and every document has
a real datetime in that field (TTL ignores documents without one).
"""

from datetime import datetime, timedelta

from mongomock_motor import AsyncMongoMockClient

from concierge.platform.db import EMAIL_INDEX, WA_MESSAGES, ensure_indexes
from concierge.skills.email.digest import run_digest
from concierge.skills.email.time_range import TimeRange
from tests.conftest import STRANGER_WA_ID, text_message_body

ONE_YEAR = 365 * 24 * 3600


async def _ttl(db, collection: str) -> dict:
    info = await db[collection].index_information()
    return info["retention_ttl"]


async def test_wa_messages_ttl_is_one_year_on_created_at(fake_db):
    ttl = await _ttl(fake_db, WA_MESSAGES)
    assert ttl["key"] == [("created_at", 1)] and ttl["expireAfterSeconds"] == ONE_YEAR


async def test_email_index_ttl_is_one_year_on_received_at(fake_db):
    ttl = await _ttl(fake_db, EMAIL_INDEX)
    assert ttl["key"] == [("received_at", 1)] and ttl["expireAfterSeconds"] == ONE_YEAR


async def test_retention_days_setting_is_used():
    db = AsyncMongoMockClient(tz_aware=True)["retention_test"]
    await ensure_indexes(db, retention_days=90)
    assert (await _ttl(db, WA_MESSAGES))["expireAfterSeconds"] == 90 * 24 * 3600
    assert (await _ttl(db, EMAIL_INDEX))["expireAfterSeconds"] == 90 * 24 * 3600


async def test_every_stored_row_has_a_ttl_date(signed_post, deps, wa_client, fake_db, md_contact, clock, vips):
    # inbound MD, outbound replies, a stranger, a blocked send, and digest emails
    await signed_post(text_message_body("ping"))
    await signed_post(text_message_body("hi", wa_from=STRANGER_WA_ID, wamid="wamid.STR"))
    await signed_post(text_message_body("last 3 days", wamid="wamid.IN0002"))
    md_contact["last_inbound_at"] = clock() - timedelta(hours=30)
    await deps.sender.send_text(md_contact, "blocked")
    await run_digest(deps, md_contact, TimeRange(clock() - timedelta(days=3), clock(), "x"))

    for row in await fake_db[WA_MESSAGES].find({}).to_list(None):
        assert isinstance(row.get("created_at"), datetime), row
    emails = await fake_db[EMAIL_INDEX].find({}).to_list(None)
    assert emails
    for doc in emails:
        assert isinstance(doc.get("received_at"), datetime), doc


async def test_old_rows_expire_and_recent_rows_stay(fake_db):
    # mongomock applies TTL indexes against the real current time, like MongoDB does.
    from concierge.platform.timeutil import utc_now
    now = utc_now()
    await fake_db[WA_MESSAGES].insert_many([
        {"wamid": "wamid.OLD", "created_at": now - timedelta(days=400)},
        {"wamid": "wamid.NEW", "created_at": now - timedelta(days=30)},
    ])
    await fake_db[EMAIL_INDEX].insert_many([
        {"graph_id": "OLD", "received_at": now - timedelta(days=366)},
        {"graph_id": "NEW", "received_at": now - timedelta(days=364)},
    ])
    assert [r["wamid"] for r in await fake_db[WA_MESSAGES].find({}).to_list(None)] == ["wamid.NEW"]
    assert [r["graph_id"] for r in await fake_db[EMAIL_INDEX].find({}).to_list(None)] == ["NEW"]


async def test_chat_history_and_drafts_are_kept_shorter_and_a_changed_setting_is_applied():
    from mongomock_motor import AsyncMongoMockClient
    from concierge.platform.db import ALERTS, DRAFTS
    db = AsyncMongoMockClient(tz_aware=True)["retention_change"]

    async def _secs(database, collection):
        return (await _ttl(database, collection))["expireAfterSeconds"]

    await ensure_indexes(db, 365)  # the old single setting
    assert await _secs(db, WA_MESSAGES) == 365 * 86400
    await ensure_indexes(db, 365, 90)  # next start with CHAT_RETENTION_DAYS=90: no manual database step
    assert await _secs(db, WA_MESSAGES) == 90 * 86400 and await _secs(db, DRAFTS) == 90 * 86400
    assert await _secs(db, EMAIL_INDEX) == 365 * 86400 and await _secs(db, ALERTS) == 365 * 86400
