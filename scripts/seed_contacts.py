"""Add / list / deactivate contacts (the allowlist). Uses MONGODB_URI from .env.

    .venv/bin/python scripts/seed_contacts.py list
    .venv/bin/python scripts/seed_contacts.py add-md 919812345678 "Mr MD Name"
    .venv/bin/python scripts/seed_contacts.py deactivate 919812345678
    .venv/bin/python scripts/seed_contacts.py add-admin admin@example.com "Admin Name"     (Phase 3)

WhatsApp numbers: country code + number, digits only, no '+' or spaces (that's Meta's wa_id format).
Only ACTIVE contacts with role "md" get replies.
"""

import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.platform.db import CONTACTS  # noqa: E402
from scripts._client import open_client, pop_client  # noqa: E402
from concierge.platform.timeutil import utc_now  # noqa: E402


def normalise_wa_id(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if not 10 <= len(digits) <= 15:
        raise ValueError(f"'{raw}' doesn't look like a WhatsApp number with country code (e.g. 919812345678)")
    return digits


async def add_md(db, wa_id: str, name: str) -> str:
    wa_id = normalise_wa_id(wa_id)
    now = utc_now()
    await db[CONTACTS].update_one(
        {"wa_id": wa_id},
        {"$set": {"name": name, "roles": ["md"], "active": True, "updated_at": now},
         "$setOnInsert": {"wa_id": wa_id, "created_at": now, "last_inbound_at": None, "last_digest_until": None}},
        upsert=True,
    )
    return wa_id


async def add_admin(db, email: str, name: str) -> str:
    email = email.strip().lower()
    if "@" not in email:
        raise ValueError("admin needs a Microsoft sign-in email")
    now = utc_now()
    await db[CONTACTS].update_one(
        {"email": email},
        {"$set": {"name": name, "roles": ["admin"], "active": True, "updated_at": now},
         "$setOnInsert": {"email": email, "created_at": now}},
        upsert=True,
    )
    return email


async def deactivate(db, wa_id: str) -> bool:
    result = await db[CONTACTS].update_one({"wa_id": normalise_wa_id(wa_id)},
                                           {"$set": {"active": False, "updated_at": utc_now()}})
    return result.matched_count == 1


async def main(argv: list[str]) -> int:
    if not argv or argv[0] not in {"list", "add-md", "add-admin", "deactivate"}:
        print(__doc__)
        return 1
    argv, slug = pop_client(argv)
    db, _settings, tenant = await open_client(slug, indexes=True)
    print(f"client: {tenant['slug']}")
    cmd = argv[0]
    if cmd == "list":
        async for c in db[CONTACTS].find({}).sort("created_at", 1):
            print(f"{'ACTIVE  ' if c.get('active') else 'inactive'}  {','.join(c.get('roles', [])):6}  "
                  f"{c.get('wa_id') or c.get('email')}  {c.get('name', '')}")
    elif cmd == "add-md" and len(argv) == 3:
        print("added/updated MD:", await add_md(db, argv[1], argv[2]))
    elif cmd == "add-admin" and len(argv) == 3:
        print("added/updated admin:", await add_admin(db, argv[1], argv[2]))
    elif cmd == "deactivate" and len(argv) == 2:
        print("deactivated" if await deactivate(db, argv[1]) else "not found")
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
