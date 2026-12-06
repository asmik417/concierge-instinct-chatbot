"""Point the bot at a different mailbox. Run on the server, from /opt/concierge.

    .venv/bin/python scripts/switch_mailbox.py sam.lee@acme.com      # stage 1: you as the MD
    .venv/bin/python scripts/switch_mailbox.py md@example.com               # stage 2: the real MD
    .venv/bin/python scripts/switch_mailbox.py md@example.com --no-restart  # only .env + database

What it does, in order:
  1. Sets the mailbox in the client's record (tenants collection), which is what the bot reads.
     MD_MAILBOX in .env is rewritten too, so check_graph.py tests the same mailbox.
     With several clients add --client <name> (scripts/tenants.py list).
  2. Wipes what the old mailbox left in MongoDB: email_index rows (subjects, senders)
     and drafts. Every contact's "last asked" time is reset, so the first digest for the
     new mailbox looks back a full day instead of "since the last ask on the old one".
     WhatsApp history, Claude call logs, contacts and the VIP list are kept.
  3. Restarts the service (sudo systemctl restart concierge) and runs
     scripts/check_graph.py, which must print PASS for the new mailbox.

The same Entra credentials work for both mailboxes (the IT app's credentials
are not scoped to one mailbox).
"""

import argparse
import asyncio
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.platform.config import get_settings  # noqa: E402
from concierge.platform.db import CONTACTS, DRAFTS, EMAIL_INDEX  # noqa: E402
from concierge.tenants.registry import update_tenant  # noqa: E402
from scripts._client import open_client  # noqa: E402
from concierge.platform.timeutil import utc_now  # noqa: E402

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SERVICE = "concierge"


def rewrite_env(text: str, mailbox: str) -> tuple[str, str | None]:
    """Returns (new .env text, previous MD_MAILBOX or None). Only the MD_MAILBOX line changes."""
    mailbox = mailbox.strip().lower()
    if not EMAIL_RE.match(mailbox):
        raise ValueError(f"'{mailbox}' is not an email address")
    lines = text.splitlines(keepends=True)
    previous = None
    found = False
    for i, line in enumerate(lines):
        if re.match(r"^\s*MD_MAILBOX\s*=", line):
            previous = line.split("=", 1)[1].strip().strip('"').strip("'")
            lines[i] = f"MD_MAILBOX={mailbox}\n"
            found = True
            break
    if not found:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"MD_MAILBOX={mailbox}\n")
    return "".join(lines), previous


async def reset_mailbox_state(db) -> dict[str, int]:
    """Deletes what belongs to the old mailbox. Returns counts for the log."""
    emails = await db[EMAIL_INDEX].delete_many({})
    drafts = await db[DRAFTS].delete_many({})
    contacts = await db[CONTACTS].update_many(
        {"last_digest_until": {"$ne": None}},
        {"$set": {"last_digest_until": None, "updated_at": utc_now()}},
    )
    return {"email_index": emails.deleted_count, "drafts": drafts.deleted_count,
            "contacts_reset": contacts.modified_count}


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mailbox", help="the mailbox the bot should read, e.g. md@example.com")
    parser.add_argument("--no-restart", action="store_true", help="change .env and the database only")
    parser.add_argument("--env", default=".env", help="path to the .env file (default: ./.env)")
    parser.add_argument("--client", help="which client's bot (default: the only one)")
    args = parser.parse_args()

    env_path = Path(args.env)
    if not env_path.exists():
        print(f"FAIL  {env_path} not found; run from the project directory")
        return 1

    try:
        new_text, previous = rewrite_env(env_path.read_text(encoding="utf-8"), args.mailbox)
    except ValueError as exc:
        print(f"FAIL  {exc}")
        return 1
    mailbox = args.mailbox.strip().lower()
    env_path.write_text(new_text, encoding="utf-8")  # same file, so chmod 600 is kept
    print(f"OK    MD_MAILBOX: {previous or '(unset)'} -> {mailbox}")

    get_settings.cache_clear()
    db, _settings, tenant = await open_client(args.client)
    await update_tenant(db.raw, utc_now, tenant["slug"], {"mailboxes": [{"provider": "outlook", "address": mailbox}]})
    print(f"OK    client {tenant['slug']} now reads {mailbox}")
    counts = await reset_mailbox_state(db)
    print(f"OK    cleared {counts['email_index']} email_index rows, {counts['drafts']} drafts; "
          f"reset 'last asked' on {counts['contacts_reset']} contact(s)")

    if args.no_restart:
        print("NOTE  not restarted. Run: sudo systemctl restart concierge && .venv/bin/python scripts/check_graph.py")
        return 0

    restart = subprocess.run(["sudo", "systemctl", "restart", SERVICE])
    if restart.returncode != 0:
        print(f"FAIL  could not restart {SERVICE}; run: sudo systemctl restart {SERVICE}")
        return 1
    print(f"OK    {SERVICE} restarted")

    check = subprocess.run([sys.executable, str(Path(__file__).with_name("check_graph.py"))])
    if check.returncode != 0:
        print(f"FAIL  check_graph.py did not pass for {mailbox}; see the lines above")
        return 1
    print(f"DONE  the bot now reads {mailbox}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
