"""Manage the clients (bots). Uses MONGODB_URI from .env. Run on the server.

    .venv/bin/python scripts/tenants.py list
    .venv/bin/python scripts/tenants.py add <slug> "<Name>" [--number <phone_number_id>] [--mailbox <address>]
    .venv/bin/python scripts/tenants.py set <slug> number <phone_number_id>
    .venv/bin/python scripts/tenants.py set <slug> mailbox <address>
    .venv/bin/python scripts/tenants.py set <slug> name "<Company name>"     (or: slug <new-slug>)
    .venv/bin/python scripts/tenants.py set <slug> <setting> <value>      e.g. watches_enabled true
    .venv/bin/python scripts/tenants.py unset <slug> <setting>
    .venv/bin/python scripts/tenants.py lock <slug>         LOST PHONE: stops reading mail and showing anything, at once
    .venv/bin/python scripts/tenants.py unlock <slug>       (a person with their own sign-in unlocks by signing in again)
    .venv/bin/python scripts/tenants.py disable <slug>      (the bot ignores every message; data is kept)
    .venv/bin/python scripts/tenants.py enable <slug>

People who connect their OWN mailbox with a Microsoft sign-in (tenants/onboarding.py):

    .venv/bin/python scripts/tenants.py org-add <org> "<Company>" --domain acme.com [--domain ...]
                                                 [--ms-tenant <Microsoft tenant id>]
    .venv/bin/python scripts/tenants.py org-list
    .venv/bin/python scripts/tenants.py org-set <org> <setting> <value>     e.g. new_email_enabled true
                                                 (for the company: its future invites AND its existing accounts)
    .venv/bin/python scripts/tenants.py org-template-add <org> "<name>" --subject "<subject>" --file <text file>
                                                 (a company email template, for everyone in that company;
                                                  blanks are written {client name}; same name = replace)
    .venv/bin/python scripts/tenants.py org-template-list <org>
    .venv/bin/python scripts/tenants.py org-template-remove <org> "<name>"
    .venv/bin/python scripts/tenants.py invite <org> <whatsapp number> <work email> "<Name>"
    .venv/bin/python scripts/tenants.py disconnect <slug>      (deletes that person's stored sign-in)

"invite" creates the person's account. When they next write to the bot they get a one-time
"sign in with Microsoft" link, and must sign in as exactly that work email.

--number is Meta's phone number ID, not the phone number. Without it the account goes on the
employee number (EMPLOYEE_PHONE_NUMBER_ID, the front-desk bot's number), where the bot tells people apart
by who is writing. The MD's number (WA_PHONE_NUMBER_ID) holds exactly one account, the MD's, and
every command here refuses to put a second one on it. After "add", give the client its people with
scripts/seed_contacts.py --client <slug> add-md <whatsapp number> "<name>".
The running service picks up every change within one message; no restart needed.
"""

import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.platform.config import Settings  # noqa: E402
from concierge.platform.db import CONTACTS, ORGS, TENANTS  # noqa: E402
from concierge.platform.timeutil import utc_now  # noqa: E402
from concierge.tenants import onboarding  # noqa: E402
from concierge.tenants.numbers import check_placement, employee_number  # noqa: E402
from concierge.tenants.registry import OVERRIDABLE, Platform, create_tenant, tenant_settings, update_tenant  # noqa: E402

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def parse_value(text: str):
    """'true' -> True, '5' -> 5, anything else stays text."""
    if text.lower() in {"true", "false"}:
        return text.lower() == "true"
    return int(text) if re.fullmatch(r"-?\d+", text) else text


def describe(tenant: dict, people: int) -> str:
    boxes = ", ".join(
        f"{b['address']} ({b.get('provider', 'outlook')}"
        + (f", own sign-in: {b.get('status', 'ok')}" if b.get("auth") == "delegated" else ", shared app access") + ")"
        for b in tenant.get("mailboxes") or [])
    if not boxes:
        boxes = "not connected yet (invited)" if tenant.get("owner_email") else "no mailbox"
    if tenant.get("org"):
        boxes += f"   org: {tenant['org']}   owner: {tenant.get('owner_email')}"
    overrides = ", ".join(f"{k}={v}" for k, v in sorted((tenant.get("settings") or {}).items())) or "-"
    return (f"{'LOCKED  ' if tenant.get('locked') else 'ACTIVE  ' if tenant.get('active') else 'disabled'}  {tenant['slug']:20} {tenant.get('name', '')}\n"
            f"            number id: {tenant.get('wa_phone_number_id') or '(none)'}   mailbox: {boxes}\n"
            f"            people: {people}   settings: {overrides}")


async def add(db, base: Settings, slug: str, name: str, number: str | None, mailbox: str | None) -> str:
    slug = slug.strip().lower()
    if not SLUG_RE.match(slug):
        raise ValueError("slug: lowercase letters, digits and '-', 2 to 31 characters")
    if mailbox and not EMAIL_RE.match(mailbox):
        raise ValueError(f"'{mailbox}' is not an email address")
    if await db[TENANTS].find_one({"slug": slug}):
        raise ValueError(f"client '{slug}' already exists")
    number = number or employee_number(base)  # never defaults to the MD's number
    await check_placement(db, base, number)
    tenant = await create_tenant(db, utc_now, slug, name, number, mailbox or "")
    return tenant["slug"]


async def set_value(db, base: Settings, slug: str, key: str, value: str) -> None:
    tenant = await db[TENANTS].find_one({"slug": slug})
    if tenant is None:
        raise ValueError(f"no client '{slug}'")
    if key == "number":
        await check_placement(db, base, value.strip(), moving_slug=slug)
        changes = {"wa_phone_number_id": value.strip()}
    elif key == "name":
        changes = {"name": value.strip()}
    elif key == "slug":
        if not SLUG_RE.match(value) or await db[TENANTS].find_one({"slug": value}):
            raise ValueError("slug: lowercase letters, digits and '-', 2 to 31 characters, not already used")
        changes = {"slug": value}
    elif key == "mailbox":
        if not EMAIL_RE.match(value):
            raise ValueError(f"'{value}' is not an email address")
        changes = {"mailboxes": [{"provider": "outlook", "address": value.strip().lower()}]}
    elif key in OVERRIDABLE:
        settings = {**(tenant.get("settings") or {}), key: parse_value(value)}
        tenant_settings(base, {**tenant, "settings": settings})  # raises if the value has the wrong type
        changes = {"settings": settings}
    else:
        raise ValueError(f"unknown setting '{key}'. Allowed: name, slug, number, mailbox, {', '.join(sorted(OVERRIDABLE))}")
    await update_tenant(db, utc_now, slug, changes)


async def org_set_value(db, base: Settings, org_slug: str, key: str, value: str) -> int:
    """One setting for a whole company: stored on the org (new invites start with it) and on each of its
    accounts. Returns how many accounts were changed."""
    org = await db[ORGS].find_one({"slug": org_slug})
    if org is None:
        raise ValueError(f"no org '{org_slug}'")
    if key not in OVERRIDABLE:
        raise ValueError(f"unknown setting '{key}'. Allowed: {', '.join(sorted(OVERRIDABLE))}")
    parsed = parse_value(value)
    tenant_settings(base, {"slug": org_slug, "settings": {key: parsed}})  # raises if the value has the wrong type
    await db[ORGS].update_one({"slug": org_slug}, {"$set": {f"settings.{key}": parsed, "updated_at": utc_now()}})
    slugs = [t["slug"] async for t in db[TENANTS].find({"org": org_slug})]
    for slug in slugs:
        await set_value(db, base, slug, key, value)
    return len(slugs)


async def _sync_org_templates(db, org_slug: str, rows: list[dict]) -> int:
    await db[ORGS].update_one({"slug": org_slug}, {"$set": {"templates": rows, "updated_at": utc_now()}})
    org = await db[ORGS].find_one({"slug": org_slug})
    accounts = await db[TENANTS].find({"org": org_slug}).to_list(None)
    for tenant in accounts:
        await onboarding.copy_org_templates(db, tenant, org, utc_now())
    return len(accounts)


async def org_template_add(db, org_slug: str, name: str, subject: str, body: str) -> int:
    """Add or replace one company template; every account of the company gets it. Returns the number of accounts."""
    from concierge.skills.email.templates import check_text, template_key
    org = await db[ORGS].find_one({"slug": org_slug})
    if org is None:
        raise ValueError(f"no org '{org_slug}'")
    name, subject, body, problem = check_text(name, subject, body)
    if problem:
        raise ValueError(problem)
    key = template_key(name)
    rows = [t for t in org.get("templates") or [] if t["key"] != key]
    rows.append({"key": key, "name": name, "subject": subject, "body": body})
    return await _sync_org_templates(db, org_slug, sorted(rows, key=lambda t: t["key"]))


async def org_template_remove(db, org_slug: str, name: str) -> int:
    from concierge.skills.email.templates import template_key
    org = await db[ORGS].find_one({"slug": org_slug})
    if org is None:
        raise ValueError(f"no org '{org_slug}'")
    key = template_key(name)
    rows = [t for t in org.get("templates") or [] if t["key"] != key]
    if len(rows) == len(org.get("templates") or []):
        raise ValueError(f"org '{org_slug}' has no template '{name}'")
    return await _sync_org_templates(db, org_slug, rows)


async def unset_value(db, slug: str, key: str) -> None:
    tenant = await db[TENANTS].find_one({"slug": slug})
    if tenant is None:
        raise ValueError(f"no client '{slug}'")
    settings = {k: v for k, v in (tenant.get("settings") or {}).items() if k != key}
    await update_tenant(db, utc_now, slug, {"settings": settings})


def _option(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


async def main(argv: list[str]) -> int:
    from concierge.platform.config import get_settings
    from concierge.platform.db import connect, ensure_indexes
    base = get_settings()
    db = connect(base)
    await ensure_indexes(db, base.retention_days, base.chat_retention_days)
    try:
        if argv[:1] == ["list"]:
            async for t in db[TENANTS].find({}).sort("created_at", 1):
                print(describe(t, await db[CONTACTS].count_documents({"tenant_id": t["_id"], "active": True})))
        elif argv[:1] == ["add"] and len(argv) >= 3:
            print("added client:", await add(db, base, argv[1], argv[2], _option(argv, "--number"), _option(argv, "--mailbox")))
        elif argv[:1] == ["set"] and len(argv) == 4:
            await set_value(db, base, argv[1], argv[2], argv[3])
            print("ok")
        elif argv[:1] == ["unset"] and len(argv) == 3:
            await unset_value(db, argv[1], argv[2])
            print("ok")
        elif argv[:1] == ["org-add"] and len(argv) >= 3:
            domains = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--domain"]
            org = await onboarding.create_org(db, utc_now, argv[1], argv[2], domains, _option(argv, "--ms-tenant") or "")
            print(f"added org {org['slug']}: sign-ins accepted from {', '.join(org['domains'])}")
        elif argv[:1] == ["org-set"] and len(argv) == 4:
            changed = await org_set_value(db, base, argv[1], argv[2], argv[3])
            print(f"ok: org {argv[1]} and {changed} account(s)")
        elif argv[:1] == ["org-template-add"] and len(argv) >= 3 and _option(argv, "--subject") and _option(argv, "--file"):
            body = Path(_option(argv, "--file")).read_text(encoding="utf-8")
            n = await org_template_add(db, argv[1], argv[2], _option(argv, "--subject"), body)
            print(f"ok: template '{argv[2]}' for org {argv[1]} and {n} account(s)")
        elif argv[:1] == ["org-template-remove"] and len(argv) == 3:
            print(f"ok: removed for org {argv[1]} and {await org_template_remove(db, argv[1], argv[2])} account(s)")
        elif argv[:1] == ["org-template-list"] and len(argv) == 2:
            org = await db[ORGS].find_one({"slug": argv[1]}) or {}
            for t in org.get("templates") or []:
                print(f"{t['name']:30} subject: {t['subject']}")
            print(f"{len(org.get('templates') or [])} company template(s)")
        elif argv[:1] == ["org-list"]:
            async for o in db[ORGS].find({}).sort("created_at", 1):
                print(f"{'ACTIVE  ' if o.get('active') else 'disabled'}  {o['slug']:16} {o.get('name', '')}   "
                      f"domains: {', '.join(o['domains'])}   Microsoft tenant: {o.get('ms_tenant_id') or '(from .env)'}")
        elif argv[:1] == ["invite"] and len(argv) == 5:
            tenant = await onboarding.invite(Platform(settings=base, db=db, clock=utc_now), argv[1], argv[2], argv[3], argv[4])
            print(f"invited: account {tenant['slug']}. They get the sign-in link when they next write to the bot.")
        elif argv[:1] == ["disconnect"] and len(argv) == 2:
            tenant = await db[TENANTS].find_one({"slug": argv[1]})
            done = tenant is not None and await onboarding.disconnect(Platform(settings=base, db=db, clock=utc_now), tenant)
            print("disconnected: the stored sign-in is deleted" if done else "nothing to disconnect")
        elif argv[:1] in (["lock"], ["unlock"]) and len(argv) == 2:
            tenant = await db[TENANTS].find_one({"slug": argv[1]})
            if tenant is None:
                raise ValueError(f"no client '{argv[1]}'")
            action = onboarding.lock if argv[0] == "lock" else onboarding.unlock
            await action(Platform(settings=base, db=db, clock=utc_now), tenant, by="admin")
            print(f"{argv[0]}ed {argv[1]}" + (": takes effect at the next message or inbox check" if argv[0] == "lock" else ""))
        elif argv[:1] in (["enable"], ["disable"]) and len(argv) == 2:
            found = await update_tenant(db, utc_now, argv[1], {"active": argv[0] == "enable"})
            print(f"{argv[0]}d" if found else "not found")
        else:
            print(__doc__)
            return 1
    except Exception as exc:  # ValueError from our checks, ValidationError from a wrong setting type
        print(f"FAIL  {str(exc).splitlines()[0]}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
