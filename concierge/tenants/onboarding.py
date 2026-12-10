"""Bringing a person on board: invite, "connect your mailbox" link, Microsoft sign-in, disconnect.

Words used here:
  org      a company of the group (collection `orgs`): its email domains and its Microsoft tenant
  account  one person's concierge (a row in `tenants`): that person, later their assistant or
           family, their mailbox, their data. Accounts never see each other's data (scoped_db.py).

The flow, and what protects each step:

  1. INVITE (an admin script, later the front-desk bot). Says: this WhatsApp number is this
     employee, with this work email, of this org. Creates the account with no mailbox yet.
     -> Nobody can join by themselves; a number that was not invited is ignored as before.

  2. LINK. When the invited person writes to the bot, it answers with a one-time link.
     -> 256 random bits; only its SHA-256 is stored; works for CONNECT_LINK_MINUTES;
        asking again cancels the older link.

  3. PAGE + SIGN-IN. The link opens our page, which says which WhatsApp number and which
     mailbox are about to be connected. Pressing the button (a POST, so link previews and
     scanners cannot trigger it) starts Microsoft's sign-in in that browser.
     -> The link is used up at that moment. The browser gets a cookie; the callback must come
        back in the same browser. Microsoft's reply is checked by MSAL (state, PKCE, nonce).
     -> The password and two-step verification happen on Microsoft's page. We never see them.

  4. CHECKS before anything is stored. The signed-in account must be
       - in the org's own Microsoft tenant,
       - on one of the org's email domains,
       - exactly the email address the invite named.
     -> So a link passed to a colleague cannot connect the colleague's mailbox to someone
        else's WhatsApp number: signing in as anyone but the invited person is refused.

  5. STORE. The tokens are encrypted (platform/crypto.py, key only in .env, bound to this
     account) and saved on the account. They open that one mailbox only.

Nothing here logs a link, a code, a token or a cookie.
"""

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta

from pymongo import ReturnDocument

from concierge.platform.crypto import VaultError
from concierge.platform.db import CONNECT_LINKS, CONTACTS, EMAIL_TEMPLATES, ORGS, TENANTS
from concierge.platform.logging_setup import log_event
from concierge.tenants.numbers import NumberRuleError, check_placement, employee_number
from concierge.tenants.scoped_db import ScopedDB

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
DOMAIN_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")


class OnboardingError(NumberRuleError):
    """A problem the admin can fix (shown as-is by the scripts). Number-rule problems are of this kind too."""


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def normalise_wa_id(text: str) -> str:
    digits = re.sub(r"\D", "", text or "")
    if not 8 <= len(digits) <= 15:
        raise OnboardingError("WhatsApp number: country code + number, digits only, e.g. 919812345678")
    return digits


def mask_number(wa_id: str) -> str:
    return f"+{wa_id[:2]} ••••• {wa_id[-4:]}" if len(wa_id) >= 8 else "your number"


def login_ready(platform) -> bool:
    login, vault = getattr(platform, "login", None), getattr(platform, "vault", None)
    return bool(login and login.configured and vault and vault.ready)


# ---------- orgs ----------

async def create_org(db, clock, slug: str, name: str, domains: list[str], ms_tenant_id: str = "",
                     wa_phone_number_id: str = "") -> dict:
    slug = slug.strip().lower()
    domains = [d.strip().lower().lstrip("@") for d in domains if d.strip()]
    if not SLUG_RE.match(slug):
        raise OnboardingError("org name: lowercase letters, digits and '-', 2 to 31 characters")
    if not domains or not all(DOMAIN_RE.match(d) for d in domains):
        raise OnboardingError("give at least one email domain, e.g. acme.com")
    if await db[ORGS].find_one({"slug": slug}):
        raise OnboardingError(f"org '{slug}' already exists")
    now = clock()
    org = {"slug": slug, "name": name.strip(), "active": True, "domains": domains,
           "ms_tenant_id": ms_tenant_id.strip(), "wa_phone_number_id": wa_phone_number_id.strip(),
           "settings": {},  # setting overrides every new account of this company starts with
           "created_at": now, "updated_at": now}
    await db[ORGS].insert_one(org)
    return org


def expected_ms_tenant(platform, org: dict) -> str:
    return org.get("ms_tenant_id") or platform.settings.ms_tenant_id


# ---------- 1. invite ----------

async def invite(platform, org_slug: str, wa_number: str, email: str, name: str) -> dict:
    """Create a person's account (no mailbox yet). Returns the new tenant record."""
    db, now = platform.db, platform.clock()
    org = await db[ORGS].find_one({"slug": org_slug.strip().lower(), "active": True})
    if org is None:
        raise OnboardingError(f"no active org '{org_slug}'")
    email = email.strip().lower()
    if not EMAIL_RE.match(email) or email.rsplit("@", 1)[1] not in org["domains"]:
        raise OnboardingError(f"the email must be on one of {org['slug']}'s domains: {', '.join(org['domains'])}")
    wa_id = normalise_wa_id(wa_number)
    if await db[TENANTS].find_one({"owner_email": email}):
        raise OnboardingError(f"{email} already has an account")
    # Employees always go on the employee number (the front-desk bot's). Never on the MD's number.
    number = org.get("wa_phone_number_id") or employee_number(platform.settings)
    await check_placement(db, platform.settings, number)
    # One person, one account per bot number: otherwise the bot could not tell whose account a message is for.
    for other in await db[TENANTS].find({"wa_phone_number_id": number}).to_list(None):
        if await db[CONTACTS].find_one({"tenant_id": other["_id"], "wa_id": wa_id, "active": True}):
            raise OnboardingError(f"that WhatsApp number already belongs to the account '{other['slug']}'")
    base = f"{org['slug']}-" + re.sub(r"[^a-z0-9]+", "-", email.split("@")[0]).strip("-")
    slug, n = base[:31], 1
    while await db[TENANTS].find_one({"slug": slug}):
        n += 1
        slug = f"{base[:28]}-{n}"
    tenant = {"slug": slug, "name": name.strip() or email, "active": True, "org": org["slug"],
              "owner_email": email, "wa_phone_number_id": number, "mailboxes": [],
              "settings": dict(org.get("settings") or {}),  # the services this company gives its people
              "created_at": now, "updated_at": now}
    result = await db[TENANTS].insert_one(tenant)
    tenant["_id"] = result.inserted_id
    await ScopedDB(db, tenant["_id"])[CONTACTS].insert_one({
        "name": name.strip() or email, "roles": ["md"], "wa_id": wa_id, "active": True,
        "last_inbound_at": None, "last_digest_until": None, "created_at": now, "updated_at": now})
    await copy_org_templates(db, tenant, org, now)
    log_event("account_invited", account=slug, org=org["slug"])
    return tenant


async def copy_org_templates(db, tenant: dict, org: dict, now) -> int:
    """Give one account its company's email templates (orgs.templates), marked shared so the chat cannot
    change them. Rows the account already has under the same key are replaced only if they are shared ones."""
    scoped = ScopedDB(db, tenant["_id"])[EMAIL_TEMPLATES]
    keys = [t["key"] for t in org.get("templates") or []]
    await scoped.delete_many({"shared": True, "key": {"$nin": keys}})  # a template the company removed
    done = 0
    for t in org.get("templates") or []:
        mine = await scoped.find_one({"key": t["key"]})
        if mine and not mine.get("shared"):
            continue  # the person's own template of that name stays theirs
        await scoped.update_one({"key": t["key"]},
                                {"$set": {"name": t["name"], "subject": t["subject"], "body": t["body"], "shared": True,
                                          "updated_at": now}, "$setOnInsert": {"created_at": now}}, upsert=True)
        done += 1
    return done


async def org_for_email(db, email: str) -> dict | None:
    domain = email.strip().lower().rsplit("@", 1)[-1]
    return await db[ORGS].find_one({"domains": domain, "active": True})


# ---------- 2. link ----------

async def new_connect_link(platform, tenant: dict, contact: dict) -> str | None:
    """A fresh one-time link for this account, or None if sign-in is not available for it."""
    if not login_ready(platform) or not tenant.get("owner_email") or not tenant.get("org"):
        return None
    now = platform.clock()
    await platform.db[CONNECT_LINKS].delete_many({"tenant_id": tenant["_id"]})  # older links stop working
    token = secrets.token_urlsafe(32)
    await platform.db[CONNECT_LINKS].insert_one({
        "token_hash": _hash(token), "tenant_id": tenant["_id"], "wa_id": contact.get("wa_id"), "status": "new",
        "created_at": now, "expires_at": now + timedelta(minutes=platform.settings.connect_link_minutes)})
    return platform.settings.app_base_url.rstrip("/") + "/connect/" + token


async def connect_message(platform, tenant: dict, contact: dict) -> tuple[str, str | None]:
    """What the bot says to a person whose account has no working mailbox: (text, link or None)."""
    link = await new_connect_link(platform, tenant, contact) if platform is not None else None
    if link is None:
        if tenant.get("locked"):
            return "🔒 This assistant is locked. Ask IT support to unlock it.", None
        return "No mailbox is connected to this assistant yet. Please contact support.", None
    if tenant.get("locked"):
        return ("🔒 This assistant is locked.\nTo unlock it, tap the button and sign in as "
                f"*{tenant['owner_email']}* on Microsoft's page. The link works once, for "
                f"{platform.settings.connect_link_minutes} minutes."), link
    again = any(b.get("status") == "reconnect" for b in tenant.get("mailboxes") or [])
    minutes = platform.settings.connect_link_minutes
    text = (("Your Microsoft sign-in has expired, so I can't read your mailbox any more.\n" if again else
             "Welcome to Concierge Instinct. To start, connect your work mailbox.\n")
            + f"Tap the button and sign in as *{tenant['owner_email']}* on Microsoft's page. "
              "I never see your password.\n"
              f"The link works once, for {minutes} minutes. Do not forward it.")
    return text, link


async def peek_link(platform, token: str) -> tuple[dict, dict] | None:
    """(link, tenant) if the link can still be used to START a sign-in. Changes nothing."""
    link = await platform.db[CONNECT_LINKS].find_one(
        {"token_hash": _hash(token or ""), "status": "new", "expires_at": {"$gt": platform.clock()}})
    if link is None:
        return None
    tenant = await platform.db[TENANTS].find_one({"_id": link["tenant_id"], "active": True})
    return (link, tenant) if tenant else None


# ---------- 3. sign-in ----------

async def start_signin(platform, token: str) -> tuple[str, str] | None:
    """Use the link up and begin Microsoft's sign-in. -> (Microsoft URL, browser secret for the cookie)."""
    if not login_ready(platform):
        return None
    found = await peek_link(platform, token)
    if found is None:
        return None
    link, tenant = found
    org = await platform.db[ORGS].find_one({"slug": tenant.get("org"), "active": True})
    if org is None:
        return None
    # one-time: only the first request moves it from "new" to "starting"
    claimed = await platform.db[CONNECT_LINKS].find_one_and_update(
        {"_id": link["_id"], "status": "new"}, {"$set": {"status": "starting"}})
    if claimed is None:
        return None
    flow = await platform.login.start(expected_ms_tenant(platform, org), tenant["owner_email"])
    browser_secret = secrets.token_urlsafe(32)
    await platform.db[CONNECT_LINKS].update_one({"_id": link["_id"]}, {"$set": {
        "status": "started", "state": flow["state"], "browser_hash": _hash(browser_secret),
        "flow_enc": platform.vault.seal(link["_id"], json.dumps(flow))}})  # the flow holds the PKCE verifier
    return flow["auth_uri"], browser_secret


@dataclass
class ConnectOutcome:
    ok: bool
    reason: str = ""  # "expired" | "browser" | "signin" | "wrong_tenant" | "wrong_account" | "error"
    tenant: dict | None = None
    email: str = ""


async def finish_signin(platform, query: dict, browser_secret: str | None) -> ConnectOutcome:
    """Microsoft sent the browser back. Check everything, then store the encrypted tokens."""
    if not login_ready(platform):
        return ConnectOutcome(False, "error")
    db, now = platform.db, platform.clock()
    state = query.get("state") or ""
    # one-time: whatever happens next, this sign-in attempt cannot be replayed
    link = await db[CONNECT_LINKS].find_one_and_update(
        {"state": state, "status": "started", "expires_at": {"$gt": now}} if state else {"_id": None},
        {"$set": {"status": "finishing"}}, return_document=ReturnDocument.BEFORE)
    if link is None:
        return ConnectOutcome(False, "expired")

    async def fail(reason: str, **log) -> ConnectOutcome:
        await db[CONNECT_LINKS].update_one({"_id": link["_id"]},
                                           {"$set": {"status": f"failed_{reason}"}, "$unset": {"flow_enc": ""}})
        log_event("mailbox_connect_refused", level="warning", reason=reason, **log)
        return ConnectOutcome(False, reason)

    if not browser_secret or not hmac.compare_digest(_hash(browser_secret), link.get("browser_hash") or ""):
        return await fail("browser")
    tenant = await db[TENANTS].find_one({"_id": link["tenant_id"], "active": True})
    org = await db[ORGS].find_one({"slug": (tenant or {}).get("org"), "active": True})
    if tenant is None or org is None:
        return await fail("error")
    try:
        flow = json.loads(platform.vault.open(link["_id"], link.get("flow_enc") or ""))
    except VaultError:
        return await fail("error")
    ms_tenant = expected_ms_tenant(platform, org)
    result = await platform.login.finish(ms_tenant, flow, dict(query))
    if not result.ok:
        return await fail("signin", account=tenant["slug"], error=result.error[:80])

    # 4. the checks
    if not result.ms_tenant_id or result.ms_tenant_id.lower() != ms_tenant.lower():
        return await fail("wrong_tenant", account=tenant["slug"])
    domain = result.email.rsplit("@", 1)[-1]
    if domain not in org["domains"] or result.email != tenant["owner_email"].lower():
        return await fail("wrong_account", account=tenant["slug"])

    # 5. store
    box = {"provider": "outlook", "address": result.email, "auth": "delegated", "ms_tenant_id": result.ms_tenant_id,
           "token_enc": platform.vault.seal(tenant["_id"], result.cache), "connected_at": now, "status": "ok"}
    await db[TENANTS].update_one({"_id": tenant["_id"]},
                                 {"$set": {"mailboxes": [box], "locked": False, "updated_at": now},
                                  "$inc": {"rev": 1}})  # signing in again is also how a locked account is unlocked
    await db[CONNECT_LINKS].delete_many({"tenant_id": tenant["_id"]})
    log_event("mailbox_connected", account=tenant["slug"], org=org["slug"])
    return ConnectOutcome(True, tenant={**tenant, "mailboxes": [box]}, email=result.email)


# ---------- lock ----------

async def lock(platform, tenant: dict, by: str) -> None:
    """Stop the bot from reading mail or showing anything for this account, at once.

    For a lost or borrowed phone. A person's own Microsoft sign-in is deleted, so the only way
    back in is to sign in with Microsoft again (password + two-step), which a phone thief cannot do.
    An account on shared app access can only be unlocked by an admin (scripts/tenants.py unlock)."""
    own_signin = any(b.get("auth") == "delegated" for b in tenant.get("mailboxes") or [])
    changes = {"locked": True, "locked_at": platform.clock(), "locked_by": by, "updated_at": platform.clock()}
    if own_signin:
        changes["mailboxes"] = []
    await platform.db[TENANTS].update_one({"_id": tenant["_id"]}, {"$set": changes, "$inc": {"rev": 1}})
    await platform.db[CONNECT_LINKS].delete_many({"tenant_id": tenant["_id"]})
    log_event("account_locked", account=tenant.get("slug"), by=by)


async def unlock(platform, tenant: dict, by: str) -> None:
    await platform.db[TENANTS].update_one(
        {"_id": tenant["_id"]},
        {"$set": {"locked": False, "updated_at": platform.clock()}, "$inc": {"rev": 1}})
    log_event("account_unlocked", account=tenant.get("slug"), by=by)


# ---------- disconnect ----------

async def disconnect(platform, tenant: dict) -> bool:
    """Forget the person's sign-in tokens. Their stored data (email index, history) is kept."""
    if not any(b.get("auth") == "delegated" for b in tenant.get("mailboxes") or []):
        return False
    await platform.db[TENANTS].update_one({"_id": tenant["_id"]},
                                          {"$set": {"mailboxes": [], "updated_at": platform.clock()},
                                           "$inc": {"rev": 1}})
    await platform.db[CONNECT_LINKS].delete_many({"tenant_id": tenant["_id"]})
    log_event("mailbox_disconnected", account=tenant["slug"])
    return True
