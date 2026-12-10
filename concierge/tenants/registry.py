"""The client registry: one record per bot.

Concierge Instinct is the service. A tenant (client) is one company of the group that uses it.

A tenant (client) is one row in the `tenants` collection:

    slug                 "acme"         short name used in scripts and logs
    name                 "Acme Energy"        the company
    active               true / false         an inactive bot ignores every message
    wa_phone_number_id   "100000000000001"   the WhatsApp number this bot answers on. Several clients
                                              may share one number (the shared "Concierge" number): the
                                              sender's own WhatsApp id then decides whose bot answers.
    mailboxes            [{"provider": "outlook", "address": "someone@company.com"}]
    settings             {"timezone": "Asia/Kolkata", "watches_enabled": true, ...}
                         per-client overrides of the values in .env (see OVERRIDABLE)

Bots turns tenants into running bots. Each bot is a Deps bundle of its own:
its own ScopedDB (so it only ever sees its own rows), its own mailbox, its own
WhatsApp sender, its own settings. The orchestrator asks
`bots.for_message(...)` for every incoming message and `bots.active()` for the
background inbox check.

Today all bots share the platform's WhatsApp token, Microsoft credentials and
Anthropic key (from .env). Per-client credentials and more mailbox providers
(Gmail, IMAP) plug in at build_mailbox() / build_bot().
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from concierge.brain.classifier import ClaudeClassifier, FakeClassifier
from concierge.brain.claude import ClaudeClient
from concierge.channels.whatsapp.client import BridgeWhatsAppClient, FakeWhatsAppClient, WhatsAppCloudClient
from concierge.channels.whatsapp.sender import WhatsAppSender
from concierge.connectors.mail.outlook import FakeMailbox, GraphMailbox
from concierge.connectors.mail.outlook_auth import GraphTokenProvider
from concierge.connectors.mail.outlook_login import DelegatedTokenProvider
from concierge.platform.config import Settings
from concierge.platform.crypto import VaultError
from concierge.platform.db import TENANT_SCOPED, TENANTS, WA_MESSAGES
from concierge.platform.deps import Deps
from concierge.platform.logging_setup import log_event
from concierge.platform.timeutil import Clock
from concierge.tenants.numbers import is_employee_number, is_md_number
from concierge.tenants.people import find_allowed_contact
from concierge.tenants.scoped_db import TENANT_FIELD, ScopedDB

FALLBACK_SLUG = "first-client"  # used only if .env has no MD_MAILBOX to name the first client after
FAKE_EMAILS = Path(__file__).resolve().parent.parent.parent / "tests" / "fixtures" / "emails.json"

# Settings a client may override. Everything else (secrets, limits, infrastructure) is platform-wide.
OVERRIDABLE = {
    "timezone", "default_lookback", "max_important_messages", "internal_domains", "reply_signature",
    "inbox_watch_enabled", "watches_enabled", "new_email_enabled", "email_templates_enabled", "email_attachments_enabled", "alerts_whatsapp", "templates_enabled",
    "alert_daily_cap", "alert_quiet_start", "alert_quiet_end",
    "services", "lesson_words_per_day",
}


@dataclass
class Platform:
    """What every bot shares: the .env settings, the real database, the clock, and the two things
    that let a person connect their own mailbox (Microsoft sign-in + the token vault)."""
    settings: Settings
    db: Any
    clock: Clock
    login: Any = None  # connectors.mail.outlook_login.MicrosoftLogin
    vault: Any = None  # platform.crypto.TokenVault


def first_mailbox(tenant: dict) -> dict | None:
    boxes = tenant.get("mailboxes") or []
    return boxes[0] if boxes else None


def tenant_settings(base: Settings, tenant: dict) -> Settings:
    """The platform settings with this client's number, mailbox and overrides applied."""
    update: dict = {k: v for k, v in (tenant.get("settings") or {}).items() if k in OVERRIDABLE}
    update["wa_phone_number_id"] = tenant.get("wa_phone_number_id") or ""
    box = first_mailbox(tenant)
    update["md_mailbox"] = (box or {}).get("address", "")
    # validate, so a wrong type in a tenant record fails loudly here and not deep inside a request
    return Settings.model_validate({**base.model_dump(), **update})


def build_mailbox(platform: Platform, tenant: dict, shared: dict):
    """The client's mailbox, or None if none is connected. New providers are added here."""
    box = first_mailbox(tenant)
    if box is None or tenant.get("locked"):
        return None  # a locked account has no mailbox as far as the bot is concerned
    if box.get("auth") == "delegated" and box.get("status") == "reconnect":
        return None  # the person's sign-in stopped working; the bot offers a new link
    if platform.settings.use_fakes:
        return FakeMailbox(FAKE_EMAILS, platform.clock)
    provider = box.get("provider", "outlook")
    if provider == "outlook" and box.get("auth") == "delegated":
        return _signed_in_mailbox(platform, tenant, box)
    if provider == "outlook":
        if "graph_tokens" not in shared:
            shared["graph_tokens"] = GraphTokenProvider(platform.settings)
        return GraphMailbox(shared["graph_tokens"], box["address"])
    log_event("tenant_unknown_mail_provider", level="error", tenant=tenant.get("slug"), provider=provider)
    return None


def _signed_in_mailbox(platform: Platform, tenant: dict, box: dict):
    """The mailbox of a person who signed in with Microsoft (tenants/onboarding.py). None if the
    sign-in has to be done again; the bot then offers a new "connect" link."""
    if box.get("status") == "reconnect" or platform.login is None or platform.vault is None:
        return None
    tenant_id = tenant["_id"]
    try:
        cache = platform.vault.open(tenant_id, box.get("token_enc") or "")
    except VaultError as exc:
        log_event("mailbox_tokens_unreadable", level="error", tenant=tenant.get("slug"), error=str(exc))
        return None

    async def save(new_cache: str) -> None:
        # Microsoft rotated the tokens. updated_at is NOT touched: the running bot already holds them.
        await platform.db[TENANTS].update_one(
            {"_id": tenant_id}, {"$set": {"mailboxes.0.token_enc": platform.vault.seal(tenant_id, new_cache)}})

    async def revoked() -> None:
        # updated_at IS touched: the bot is rebuilt without a mailbox and asks the person to sign in again
        await platform.db[TENANTS].update_one(
            {"_id": tenant_id}, {"$set": {"mailboxes.0.status": "reconnect", "updated_at": platform.clock()},
                                 "$inc": {"rev": 1}})

    tokens = DelegatedTokenProvider(platform.login, box.get("ms_tenant_id") or "", cache, save, revoked)
    return GraphMailbox(tokens, box["address"])


def build_bot(platform: Platform, tenant: dict, shared: dict) -> Deps:
    settings = tenant_settings(platform.settings, tenant)
    db = ScopedDB(platform.db, tenant["_id"])
    claude = None
    if platform.settings.use_fakes:
        wa_client = shared.setdefault("fake_wa", FakeWhatsAppClient())
        classifier = FakeClassifier()
    else:
        # the MD's number: we send to Meta ourselves. The employee number: the front-desk bot sends for us.
        on_employee_number = is_employee_number(platform.settings, tenant.get("wa_phone_number_id"))
        wa_client = BridgeWhatsAppClient(settings) if on_employee_number else WhatsAppCloudClient(settings)
        claude = ClaudeClient(settings, db, platform.clock)
        classifier = ClaudeClassifier(claude, settings)
    return Deps(settings=settings, db=db, sender=WhatsAppSender(db, wa_client, settings, platform.clock),
                clock=platform.clock, mailbox=build_mailbox(platform, tenant, shared), classifier=classifier,
                claude=claude, tenant=tenant, platform=platform)


class BotSource(Protocol):
    async def for_message(self, phone_number_id: str, wa_from: str) -> Deps | None: ...
    async def for_status(self, phone_number_id: str, wamid: str) -> Deps | None: ...
    async def active(self) -> list[Deps]: ...


def _has_number(bot: Deps, phone_number_id: str) -> bool:
    return bool(phone_number_id) and bot.settings.wa_phone_number_id == phone_number_id


async def _pick(candidates: list[Deps], wa_from: str) -> Deps | None:
    """Several clients can share one WhatsApp number (the shared "Concierge" number). The sender's own
    WhatsApp id, which WhatsApp verifies, decides whose bot answers: the client that has him as an
    active contact. A stranger is handed to the oldest client on the number, which logs and ignores him."""
    if len(candidates) <= 1:
        return candidates[0] if candidates else None
    owners = [b for b in candidates if await find_allowed_contact(b.db, wa_from)]
    if len(owners) > 1:
        log_event("wa_sender_in_several_tenants", level="warning", wa_from=wa_from,
                  tenants=[(b.tenant or {}).get("slug") for b in owners])
    return owners[0] if owners else candidates[0]


async def _owner_of_wamid(candidates: list[Deps], wamid: str) -> Deps | None:
    if len(candidates) <= 1:
        return candidates[0] if candidates else None
    for bot in candidates:
        if await bot.db[WA_MESSAGES].find_one({"wamid": wamid}, {"_id": 1}):
            return bot
    return None


class Bots:
    """Running bots, built from the tenants collection on demand and rebuilt when a tenant record changes."""

    def __init__(self, platform: Platform) -> None:
        self.platform = platform
        self._built: dict = {}  # tenant _id -> (change stamp, Deps)
        self._shared: dict = {}  # things bots share: the Microsoft token cache, the fake WhatsApp client

    def _bot(self, tenant: dict) -> Deps:
        stamp = (tenant.get("updated_at"), tenant.get("rev", 0))  # rev: changes even within one clock tick
        cached = self._built.get(tenant["_id"])
        if cached is None or cached[0] != stamp:
            cached = (stamp, build_bot(self.platform, tenant, self._shared))
            self._built[tenant["_id"]] = cached
            log_event("bot_built", tenant=tenant.get("slug"), mailbox=bool(cached[1].mailbox))
        return cached[1]

    async def _on_number(self, phone_number_id: str) -> list[Deps]:
        if not phone_number_id:
            return []
        tenants = await self.platform.db[TENANTS].find(
            {"wa_phone_number_id": phone_number_id, "active": True}).sort("created_at", 1).to_list(None)
        if len(tenants) > 1 and is_md_number(self.platform.settings, phone_number_id):
            # must never happen (tenants/numbers.py); if it does, the MD's number still serves only its first account
            log_event("md_number_has_several_accounts", level="critical", accounts=[t.get("slug") for t in tenants])
            tenants = tenants[:1]
        return [self._bot(t) for t in tenants]

    async def for_message(self, phone_number_id: str, wa_from: str) -> Deps | None:
        return await _pick(await self._on_number(phone_number_id), wa_from)

    async def for_status(self, phone_number_id: str, wamid: str) -> Deps | None:
        return await _owner_of_wamid(await self._on_number(phone_number_id), wamid)

    async def active(self) -> list[Deps]:
        tenants = await self.platform.db[TENANTS].find({"active": True}).sort("created_at", 1).to_list(None)
        return [self._bot(t) for t in tenants]

    async def for_tenant(self, tenant_id) -> Deps | None:
        tenant = await self.platform.db[TENANTS].find_one({"_id": tenant_id, "active": True})
        return self._bot(tenant) if tenant else None


class StaticBots:
    """A fixed set of ready-made bots (tests and the local demo)."""

    def __init__(self, *bots: Deps) -> None:
        self.bots = list(bots)

    async def for_message(self, phone_number_id: str, wa_from: str) -> Deps | None:
        return await _pick([b for b in self.bots if _has_number(b, phone_number_id)], wa_from)

    async def for_status(self, phone_number_id: str, wamid: str) -> Deps | None:
        return await _owner_of_wamid([b for b in self.bots if _has_number(b, phone_number_id)], wamid)

    async def active(self) -> list[Deps]:
        return list(self.bots)


# ---------- managing tenants (startup + scripts/tenants.py) ----------

async def create_tenant(db, clock: Clock, slug: str, name: str, wa_phone_number_id: str = "",
                        mailbox: str = "", provider: str = "outlook", settings: dict | None = None) -> dict:
    now = clock()
    tenant = {
        "slug": slug.strip().lower(),
        "name": name.strip(),
        "active": True,
        "wa_phone_number_id": wa_phone_number_id.strip() or None,
        "mailboxes": [{"provider": provider, "address": mailbox.strip().lower()}] if mailbox.strip() else [],
        "settings": dict(settings or {}),
        "created_at": now,
        "updated_at": now,
    }
    result = await db[TENANTS].insert_one(tenant)
    tenant["_id"] = result.inserted_id
    return tenant


async def update_tenant(db, clock: Clock, slug: str, changes: dict) -> bool:
    result = await db[TENANTS].update_one({"slug": slug}, {"$set": {**changes, "updated_at": clock()}, "$inc": {"rev": 1}})
    return result.matched_count == 1


async def find_tenant(db, slug: str | None) -> dict | None:
    """By slug; with no slug, the only tenant if there is exactly one."""
    if slug:
        return await db[TENANTS].find_one({"slug": slug.strip().lower()})
    tenants = await db[TENANTS].find({}).to_list(None)
    return tenants[0] if len(tenants) == 1 else None


def first_client_slug(mailbox: str) -> str:
    """Concierge Instinct is the service; a client is a company using it. The first client is named after the
    company in the .env mailbox: someone@acme.com -> "acme". Rename with scripts/tenants.py."""
    domain = mailbox.rsplit("@", 1)[-1].lower() if "@" in (mailbox or "") else ""
    label = re.sub(r"[^a-z0-9-]", "", domain.split(".")[0])
    return label if len(label) >= 2 else FALLBACK_SLUG


async def migrate_single_tenant(db, settings: Settings, clock: Clock) -> dict | None:
    """One-time move from the single-bot setup: the bot described by .env (WA_PHONE_NUMBER_ID,
    MD_MAILBOX) becomes the first tenant, and every existing row is stamped as its.
    Safe on every start: it does nothing once a tenant exists and no row is unstamped."""
    first = await db[TENANTS].find_one({}, sort=[("created_at", 1)])
    if first is None:
        slug = first_client_slug(settings.md_mailbox)
        first = await create_tenant(db, clock, slug, slug, settings.wa_phone_number_id, settings.md_mailbox)
        log_event("tenant_created_from_env", slug=first["slug"], has_number=bool(first["wa_phone_number_id"]),
                  has_mailbox=bool(first["mailboxes"]))
    stamped = 0
    for name in TENANT_SCOPED:
        result = await db[name].update_many({TENANT_FIELD: {"$exists": False}}, {"$set": {TENANT_FIELD: first["_id"]}})
        stamped += result.modified_count
    if stamped:
        log_event("tenant_rows_stamped", slug=first["slug"], rows=stamped)
    return first
