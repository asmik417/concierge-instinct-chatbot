"""scripts/seed_contacts.py logic, against the in-memory DB."""

import pytest

from concierge.platform.db import CONTACTS
from concierge.tenants.people import find_allowed_contact
from scripts.seed_contacts import add_md, deactivate, normalise_wa_id


def test_normalise_wa_id():
    assert normalise_wa_id("+91 98123 45678") == "919812345678"
    with pytest.raises(ValueError):
        normalise_wa_id("98123")


async def test_add_then_deactivate_md(fake_db):
    wa = await add_md(fake_db, "+91 98123 45678", "Test MD")
    assert await find_allowed_contact(fake_db, wa) is not None
    await add_md(fake_db, wa, "Renamed")  # idempotent update, no duplicate
    assert await fake_db[CONTACTS].count_documents({"wa_id": wa}) == 1
    assert await deactivate(fake_db, wa)
    assert await find_allowed_contact(fake_db, wa) is None
