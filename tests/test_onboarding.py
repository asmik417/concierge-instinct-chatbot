"""Connecting a person's own mailbox: invite -> one-time link -> Microsoft sign-in -> encrypted tokens.

Microsoft is faked (FakeLogin); everything else is the real code: the pages, the cookie, the
checks, the vault, the registry. The browser is an httpx client that keeps cookies.
"""

import json
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient
from pydantic import SecretStr

from concierge.connectors.mail.outlook import GraphMailbox
from concierge.connectors.mail.outlook_auth import GraphAuthError
from concierge.connectors.mail.outlook_login import LoginResult
from concierge.main import create_app
from concierge.platform.crypto import TokenVault, VaultError
from concierge.platform.db import CONNECT_LINKS, CONTACTS, EMAIL_INDEX, TENANTS, ensure_indexes
from concierge.tenants import onboarding
from concierge.tenants.registry import Bots, Platform, _signed_in_mailbox
from concierge.tenants.scoped_db import ScopedDB
from tests.conftest import OUR_PHONE_ID, MovableClock

MS_TENANT = "0000aaaa-0000-0000-0000-000000000001"
EMP_PHONE = "555000000000001"  # the front-desk bot's number, where employees live
ASHA, ASHA_WA = "asha.rao@acme.com", "919811100001"
RAVI, RAVI_WA = "ravi.k@acme.com", "919811100002"
SECRET = "s" * 40


class FakeLogin:
    """Stands in for Microsoft. `who` is the account the person signs in with."""
    configured = True

    def __init__(self) -> None:
        self.who, self.tid = ASHA, MS_TENANT
        self.valid = True  # False = Microsoft no longer honours the stored tokens
        self.rotate_to: str | None = None
        self.started: list[tuple[str, str]] = []

    async def start(self, ms_tenant_id: str, login_hint: str) -> dict:
        self.started.append((ms_tenant_id, login_hint))
        state = f"state-{len(self.started)}"
        return {"state": state, "code_verifier": "pkce-verifier-secret",
                "auth_uri": f"https://login.microsoftonline.com/{ms_tenant_id}/oauth2/v2.0/authorize?state={state}"}

    async def finish(self, ms_tenant_id: str, flow: dict, query: dict) -> LoginResult:
        if query.get("state") != flow["state"] or query.get("code") != "good-code":
            return LoginResult(False, error=query.get("error") or "invalid_grant")
        return LoginResult(True, email=self.who, name="Signed In", ms_tenant_id=self.tid, cache="MSAL-CACHE-1")

    async def silent(self, ms_tenant_id: str, cache_text: str, force_refresh: bool = False):
        if not self.valid:
            return None, None
        new, self.rotate_to = self.rotate_to, None
        return f"access-for-{new or cache_text}", new


@pytest.fixture
def clock():
    # Real "now", not the suite's fixed 30 Nov: connect links have a database TTL, and the in-memory
    # database deletes rows whose expiry is in the real past.
    return MovableClock(datetime.now(timezone.utc).replace(microsecond=0))


@pytest.fixture
async def world(clock):
    from concierge.platform.config import Settings
    settings = Settings(
        _env_file=None, app_env="dev", use_fakes=True, mongodb_uri=SecretStr("mongodb://fake"),
        wa_phone_number_id=OUR_PHONE_ID, wa_access_token=SecretStr("fake-token-xyz"),
        wa_app_secret=SecretStr("test-app-secret-123"), wa_verify_token=SecretStr("test-verify-token-123"),
        app_base_url="https://concierge.test", ms_tenant_id=MS_TENANT, ms_login_client_id="login-app",
        ms_login_client_secret=SecretStr("login-secret-123"), internal_api_secret=SecretStr(SECRET),
        employee_phone_number_id=EMP_PHONE, bridge_send_url="http://127.0.0.1:8000/internal/wa/send")
    raw = AsyncMongoMockClient(tz_aware=True)["onboarding_test"]
    await ensure_indexes(raw)
    login = FakeLogin()
    platform = Platform(settings=settings, db=raw, clock=clock, login=login,
                        vault=TokenVault(Fernet.generate_key().decode()))
    await onboarding.create_org(raw, clock, "acme", "Acme Energy", ["acme.com"])
    bots = Bots(platform)
    app = create_app()
    app.state.platform, app.state.bots = platform, bots
    n = 0

    async def whatsapp(text: str, wa_from: str):
        nonlocal n
        n += 1
        # an employee's message arrives the way it does in production: handed over by the front-desk bot
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://concierge.test") as c:
            resp = await c.post("/internal/wa/inbound", headers={"X-Concierge-Secret": SECRET}, json={
                "from": wa_from, "id": f"wamid.ON{n}", "timestamp": int(clock().timestamp()), "type": "text", "text": text})
            return resp.json()["status"]

    def sent() -> list[dict]:
        wa = bots._shared.get("fake_wa")
        return list(wa.sent) if wa else []

    def last_link() -> str:
        return sent()[-1]["interactive"]["action"]["parameters"]["url"]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://concierge.test") as browser:
        yield {"platform": platform, "raw": raw, "login": login, "bots": bots, "app": app, "browser": browser,
               "whatsapp": whatsapp, "sent": sent, "last_link": last_link}


async def invited(world, email=ASHA, wa=ASHA_WA, name="Asha Rao") -> dict:
    return await onboarding.invite(world["platform"], "acme", wa, email, name)


async def tenant_of(world, email=ASHA) -> dict:
    return await world["raw"][TENANTS].find_one({"owner_email": email})


async def sign_in(world, link: str, code: str = "good-code", browser=None):
    """Open the link, press the button, come back from Microsoft. Returns the callback response."""
    browser = browser or world["browser"]
    path = link.removeprefix("https://concierge.test")
    assert (await browser.get(path)).status_code == 200
    start = await browser.post(path)
    assert start.status_code == 303
    state = re.search(r"state=([\w-]+)", start.headers["location"]).group(1)
    return await browser.get(f"/auth/microsoft/callback?code={code}&state={state}")


# ---------- the vault ----------

def test_vault_round_trip_owner_binding_and_tampering():
    vault = TokenVault(Fernet.generate_key().decode())
    blob = vault.seal("account-1", "refresh-token-abc")
    assert "refresh-token-abc" not in blob and vault.open("account-1", blob) == "refresh-token-abc"
    with pytest.raises(VaultError, match="different account"):
        vault.open("account-2", blob)  # a blob copied into another account's record
    with pytest.raises(VaultError):
        vault.open("account-1", blob[:-4] + "AAAA")
    with pytest.raises(VaultError):
        TokenVault(Fernet.generate_key().decode()).open("account-1", blob)  # database without the key


def test_vault_key_rotation_and_missing_key():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    blob = TokenVault(old).seal("a", "secret")
    rotated = TokenVault(f"{new},{old}")
    assert rotated.open("a", blob) == "secret"
    assert TokenVault(new).open("a", rotated.seal("a", "secret")) == "secret"  # new blobs use the new key
    empty = TokenVault("")
    assert not empty.ready
    with pytest.raises(VaultError):
        empty.seal("a", "x")
    with pytest.raises(VaultError):
        TokenVault("not-a-key")


# ---------- invite ----------

async def test_invite_creates_an_account_with_no_mailbox(world):
    tenant = await invited(world)
    assert tenant["slug"] == "acme-asha-rao" and tenant["org"] == "acme" and tenant["mailboxes"] == []
    assert tenant["wa_phone_number_id"] == EMP_PHONE  # never the MD's number
    contact = await ScopedDB(world["raw"], tenant["_id"])[CONTACTS].find_one({})
    assert contact["wa_id"] == ASHA_WA and contact["roles"] == ["md"] and contact["active"] is True


async def test_invite_refuses_wrong_domain_duplicates_and_reused_numbers(world):
    await invited(world)
    with pytest.raises(onboarding.OnboardingError, match="domains"):
        await invited(world, email="asha@gmail.com", wa="919811100009")
    with pytest.raises(onboarding.OnboardingError, match="already has an account"):
        await invited(world, wa="919811100009")
    with pytest.raises(onboarding.OnboardingError, match="already belongs"):
        await invited(world, email=RAVI, wa=ASHA_WA)  # one WhatsApp number cannot own two accounts
    with pytest.raises(onboarding.OnboardingError, match="no active org"):
        await onboarding.invite(world["platform"], "nosuchorg", RAVI_WA, RAVI, "Ravi")


async def test_someone_not_invited_gets_no_reply_and_no_link(world):
    assert await world["whatsapp"]("connect", "919899999999") == "not_connected"
    assert world["sent"]() == []
    assert await world["raw"][CONNECT_LINKS].count_documents({}) == 0


# ---------- the link ----------

async def test_invited_person_gets_a_one_time_link_and_only_its_hash_is_stored(world):
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    [msg] = world["sent"]()
    assert msg["to"] == ASHA_WA and msg["interactive"]["action"]["parameters"]["display_text"] == "Microsoft sign-in"
    assert ASHA in msg["interactive"]["body"]["text"] and "never see your password" in msg["interactive"]["body"]["text"]
    link = world["last_link"]()
    token = link.rsplit("/", 1)[1]
    assert link.startswith("https://concierge.test/connect/") and len(token) >= 40
    stored = await world["raw"][CONNECT_LINKS].find_one({})
    assert token not in json.dumps(stored, default=str) and stored["status"] == "new"
    assert stored["expires_at"] - stored["created_at"] == timedelta(minutes=15)


async def test_asking_again_cancels_the_older_link_and_links_expire(world, clock):
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    first = world["last_link"]().removeprefix("https://concierge.test")
    await world["whatsapp"]("hello again", ASHA_WA)
    second = world["last_link"]().removeprefix("https://concierge.test")
    assert first != second
    assert (await world["browser"].get(first)).status_code == 410
    assert (await world["browser"].get(second)).status_code == 200
    clock.advance(minutes=16)
    assert (await world["browser"].get(second)).status_code == 410
    assert (await world["browser"].post(second)).status_code == 410
    assert (await world["browser"].get("/connect/made-up-token")).status_code == 410


async def test_page_is_safe_to_serve(world):
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    resp = await world["browser"].get(world["last_link"]().removeprefix("https://concierge.test"))
    assert resp.headers["cache-control"] == "no-store" and resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["x-frame-options"] == "DENY" and "default-src 'none'" in resp.headers["content-security-policy"]
    assert "as•••@acme.com" in resp.text and "+91 ••••• 0001" in resp.text and ASHA not in resp.text
    assert "<script" not in resp.text.lower()
    # opening the page (a link preview, a scanner) does not use the link up
    assert (await world["raw"][CONNECT_LINKS].find_one({}))["status"] == "new"


# ---------- sign-in ----------

async def test_full_sign_in_stores_encrypted_tokens_and_the_bot_works(world):
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    link = world["last_link"]().removeprefix("https://concierge.test")
    start = await world["browser"].post(link)
    assert start.status_code == 303 and start.headers["location"].startswith(f"https://login.microsoftonline.com/{MS_TENANT}/")
    cookie = start.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie and "Path=/auth/microsoft" in cookie
    assert world["login"].started == [(MS_TENANT, ASHA)]
    stored = await world["raw"][CONNECT_LINKS].find_one({})
    assert "pkce-verifier-secret" not in json.dumps(stored, default=str)  # the flow is encrypted at rest

    done = await world["browser"].get("/auth/microsoft/callback?code=good-code&state=state-1")
    assert done.status_code == 200 and "is now connected" in done.text
    tenant = await tenant_of(world)
    [box] = tenant["mailboxes"]
    assert (box["address"], box["auth"], box["status"], box["ms_tenant_id"]) == (ASHA, "delegated", "ok", MS_TENANT)
    assert "MSAL-CACHE-1" not in json.dumps(tenant, default=str)
    assert world["platform"].vault.open(tenant["_id"], box["token_enc"]) == "MSAL-CACHE-1"
    assert await world["raw"][CONNECT_LINKS].count_documents({}) == 0
    assert world["sent"]()[-1]["text"]["body"].startswith(f"✅ Your mailbox *{ASHA}* is connected.")

    await world["whatsapp"]("what should I read today?", ASHA_WA)
    assert await ScopedDB(world["raw"], tenant["_id"])[EMAIL_INDEX].count_documents({}) == 13
    assert world["sent"]()[-1]["to"] == ASHA_WA


async def test_link_and_callback_each_work_once(world):
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    link = world["last_link"]().removeprefix("https://concierge.test")
    assert (await world["browser"].post(link)).status_code == 303
    assert (await world["browser"].post(link)).status_code == 410  # the link was used up by the first press
    assert (await world["browser"].get(link)).status_code == 410
    assert (await world["browser"].get("/auth/microsoft/callback?code=good-code&state=state-1")).status_code == 200
    replay = await world["browser"].get("/auth/microsoft/callback?code=good-code&state=state-1")
    assert replay.status_code == 410
    assert (await world["browser"].get("/auth/microsoft/callback?code=good-code&state=nope")).status_code == 410
    assert (await world["browser"].get("/auth/microsoft/callback")).status_code == 410


async def test_forwarded_link_cannot_connect_a_colleagues_mailbox(world):
    """Asha sends her link to Ravi; Ravi signs in as himself. His mailbox must NOT land on her WhatsApp."""
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    world["login"].who = RAVI
    resp = await sign_in(world, world["last_link"]())
    assert resp.status_code == 400 and "different Microsoft account" in resp.text
    assert (await tenant_of(world))["mailboxes"] == []
    assert (await world["raw"][CONNECT_LINKS].find_one({}))["status"] == "failed_wrong_account"
    assert "flow_enc" not in await world["raw"][CONNECT_LINKS].find_one({})


async def test_account_from_another_microsoft_tenant_or_domain_is_refused(world):
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    world["login"].tid = "some-other-tenant"
    resp = await sign_in(world, world["last_link"]())
    assert resp.status_code == 400 and "not from your company" in resp.text
    assert (await tenant_of(world))["mailboxes"] == []


async def test_callback_must_come_from_the_browser_that_started(world):
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    link = world["last_link"]().removeprefix("https://concierge.test")
    assert (await world["browser"].post(link)).status_code == 303
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=world["app"]), base_url="https://concierge.test") as other:
        resp = await other.get("/auth/microsoft/callback?code=good-code&state=state-1")  # no cookie
        assert resp.status_code == 400 and "same browser" in resp.text
    assert (await tenant_of(world))["mailboxes"] == []
    # and that attempt is dead: the right browser cannot finish it afterwards either
    assert (await world["browser"].get("/auth/microsoft/callback?code=good-code&state=state-1")).status_code == 410


async def test_microsoft_error_or_bad_code_connects_nothing(world):
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    resp = await sign_in(world, world["last_link"](), code="stolen-or-wrong")
    assert resp.status_code == 400 and "not completed" in resp.text
    assert (await tenant_of(world))["mailboxes"] == []


# ---------- afterwards ----------

async def connected(world) -> dict:
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    assert (await sign_in(world, world["last_link"]())).status_code == 200
    return await tenant_of(world)


async def test_disconnect_deletes_the_tokens_and_offers_a_new_link(world):
    tenant = await connected(world)
    await world["whatsapp"]("Disconnect mailbox", ASHA_WA)
    assert "deleted your Microsoft sign-in" in world["sent"]()[-1]["text"]["body"]
    assert (await tenant_of(world))["mailboxes"] == []
    await world["whatsapp"]("what should I read today?", ASHA_WA)
    assert world["sent"]()[-1]["interactive"]["action"]["parameters"]["display_text"] == "Microsoft sign-in"
    # stored data was kept, and stays the account's own
    assert await ScopedDB(world["raw"], tenant["_id"])[CONTACTS].count_documents({}) == 1


async def test_tokens_refresh_rotate_and_revocation(world, clock):
    tenant = await connected(world)
    platform, login = world["platform"], world["login"]
    real = Platform(settings=platform.settings.model_copy(update={"use_fakes": False}), db=platform.db,
                    clock=clock, login=login, vault=platform.vault)
    mailbox = _signed_in_mailbox(real, tenant, tenant["mailboxes"][0])
    assert isinstance(mailbox, GraphMailbox) and mailbox.mailbox == ASHA
    assert await mailbox.tokens.get_token() == "access-for-MSAL-CACHE-1"

    login.rotate_to = "MSAL-CACHE-2"  # Microsoft issued new tokens
    before = (await tenant_of(world))["updated_at"]
    assert await mailbox.tokens.get_token() == "access-for-MSAL-CACHE-2"
    after = await tenant_of(world)
    assert platform.vault.open(tenant["_id"], after["mailboxes"][0]["token_enc"]) == "MSAL-CACHE-2"
    assert after["updated_at"] == before and "MSAL-CACHE-2" not in json.dumps(after, default=str)

    login.valid = False  # the person or IT revoked access
    clock.advance(seconds=5)
    with pytest.raises(GraphAuthError):
        await mailbox.tokens.get_token()
    assert (await tenant_of(world))["mailboxes"][0]["status"] == "reconnect"
    await world["whatsapp"]("what should I read today?", ASHA_WA)
    assert "sign-in has expired" in world["sent"]()[-1]["interactive"]["body"]["text"]


async def test_tokens_sealed_for_one_account_do_not_open_for_another(world):
    asha = await connected(world)
    ravi = await invited(world, email=RAVI, wa=RAVI_WA, name="Ravi K")
    stolen = dict(asha["mailboxes"][0], address=RAVI)  # Asha's token blob pasted onto Ravi's account
    assert _signed_in_mailbox(world["platform"], ravi, stolen) is None


async def test_without_an_encryption_key_nobody_is_offered_a_link(world):
    world["platform"].vault = TokenVault("")
    await invited(world)
    await world["whatsapp"]("hello", ASHA_WA)
    assert world["sent"]()[-1]["text"]["body"].startswith("No mailbox is connected")
    assert await world["raw"][CONNECT_LINKS].count_documents({}) == 0
    assert (await world["browser"].get("/connect/anything")).status_code == 410


# ---------- the front-desk bot's hand-over ----------

async def test_internal_invite_is_local_secret_protected_and_idempotent(world):
    body = {"phone": "+91 98111 00002", "email": RAVI, "name": "Ravi K"}
    good = {"X-Concierge-Secret": SECRET}
    assert (await world["browser"].post("/internal/invite", json=body)).status_code == 403
    assert (await world["browser"].post("/internal/invite", json=body, headers={"X-Concierge-Secret": "x" * 40})).status_code == 403
    transport = httpx.ASGITransport(app=world["app"], client=("203.0.113.9", 5555))  # came through the web server
    async with httpx.AsyncClient(transport=transport, base_url="https://concierge.test") as outside:
        assert (await outside.post("/internal/invite", json=body, headers=good)).status_code == 404
    assert await world["raw"][TENANTS].count_documents({}) == 0

    ok = (await world["browser"].post("/internal/invite", json=body, headers=good)).json()
    assert ok == {"status": "invited", "account": "acme-ravi-k"}
    again = (await world["browser"].post("/internal/invite", json=body, headers=good)).json()
    assert again["status"] == "already_invited"
    other = (await world["browser"].post("/internal/invite", headers=good,
                                         json={"phone": "919811100003", "email": "x@minerals.example", "name": "X"})).json()
    assert other["status"] == "not_eligible"
    assert (await world["browser"].post("/internal/invite", content=b"junk", headers=good)).status_code == 400

    world["platform"].settings.internal_api_secret = SecretStr("")  # switched off
    assert (await world["browser"].post("/internal/invite", json=body, headers=good)).status_code == 404


# ---------- lock (lost phone) ----------

async def test_lock_from_chat_deletes_the_sign_in_and_only_a_new_sign_in_unlocks(world):
    await connected(world)
    await world["whatsapp"]("lock", ASHA_WA)
    assert world["sent"]()[-1]["text"]["body"].startswith("🔒 Locked.")
    tenant = await tenant_of(world)
    assert tenant["locked"] is True and tenant["mailboxes"] == [] and tenant["locked_by"] == "chat"
    # whoever holds the phone now gets nothing but the sign-in link
    for text in ("what should I read today?", "summarise my last email", "hi", "SEND"):
        await world["whatsapp"](text, ASHA_WA)
        last = world["sent"]()[-1]
        assert last["type"] == "interactive" and last["interactive"]["body"]["text"].startswith("🔒 This assistant is locked.")
    assert (await sign_in(world, world["last_link"]())).status_code == 200
    tenant = await tenant_of(world)
    assert tenant["locked"] is False and tenant["mailboxes"][0]["status"] == "ok"
    await world["whatsapp"]("what should I read today?", ASHA_WA)
    assert world["sent"]()[-1]["to"] == ASHA_WA and "locked" not in json.dumps(world["sent"]()[-1])


async def test_admin_lock_stops_a_shared_access_account_and_its_inbox_check(world, clock):
    from concierge.orchestrator.watcher import watch_all_once
    from concierge.tenants.registry import create_tenant
    from scripts import tenants as tenants_script
    legacy = await create_tenant(world["raw"], clock, "legacy", "Legacy", EMP_PHONE, "boss@acme.com",
                                 settings={"inbox_watch_enabled": True})
    await ScopedDB(world["raw"], legacy["_id"])[CONTACTS].insert_one(
        {"name": "Boss", "roles": ["md"], "wa_id": "919811100077", "active": True, "last_inbound_at": None})
    assert await watch_all_once(world["bots"], {}) == 1
    await onboarding.lock(world["platform"], legacy, by="admin")
    assert await watch_all_once(world["bots"], {}) == 0  # no mail is read while locked
    await world["whatsapp"]("what should I read today?", "919811100077")
    assert world["sent"]()[-1]["text"]["body"] == "🔒 This assistant is locked. Ask IT support to unlock it."
    locked = await world["raw"][TENANTS].find_one({"slug": "legacy"})
    assert locked["mailboxes"][0]["address"] == "boss@acme.com"  # shared-access config is kept for the unlock
    assert tenants_script.describe(locked, 1).startswith("LOCKED")
    await onboarding.unlock(world["platform"], locked, by="admin")
    await world["whatsapp"]("ping", "919811100077")
    await world["whatsapp"]("what should I read today?", "919811100077")
    assert "locked" not in json.dumps(world["sent"]()[-1])


async def test_org_set_switches_a_service_for_the_company_and_its_people(world):
    from concierge.platform.db import ORGS, TENANTS
    from concierge.tenants.registry import tenant_settings
    from scripts import tenants as tenants_script
    base, raw = world["platform"].settings, world["raw"]
    before = await invited(world)
    assert tenant_settings(base, before).new_email_enabled is False  # off until the company is given it

    assert await tenants_script.org_set_value(raw, base, "acme", "new_email_enabled", "true") == 1
    assert (await raw[ORGS].find_one({"slug": "acme"}))["settings"] == {"new_email_enabled": True}
    assert tenant_settings(base, await raw[TENANTS].find_one({"slug": before["slug"]})).new_email_enabled is True
    later = await invited(world, RAVI, RAVI_WA, "Ravi K")  # a new invite starts with the company's services
    assert tenant_settings(base, later).new_email_enabled is True

    for org, key, value in (("nosuchorg", "new_email_enabled", "true"), ("acme", "wa_access_token", "x"),
                            ("acme", "new_email_enabled", "maybe")):
        with pytest.raises(Exception):
            await tenants_script.org_set_value(raw, base, org, key, value)


async def test_company_templates_reach_every_account_and_new_invites(world):
    from concierge.platform.db import EMAIL_TEMPLATES, ORGS
    from scripts import tenants as tenants_script
    raw = world["raw"]
    asha = await invited(world)
    mine = ScopedDB(raw, asha["_id"])[EMAIL_TEMPLATES]
    await mine.insert_one({"key": "quote", "name": "Quote", "subject": "My own", "body": "mine", "shared": False})

    assert await tenants_script.org_template_add(raw, "acme", "Renewal Reminder", "Renewal of {policy number}", "Dear {client name},") == 1
    assert await tenants_script.org_template_add(raw, "acme", "Quote", "Company quote", "company text") == 1
    assert [t["key"] for t in (await raw[ORGS].find_one({"slug": "acme"}))["templates"]] == ["quote", "renewal reminder"]
    rows = {t["key"]: t async for t in mine.find({})}
    assert rows["renewal reminder"]["shared"] is True and rows["renewal reminder"]["subject"] == "Renewal of {policy number}"
    assert rows["quote"]["shared"] is False and rows["quote"]["subject"] == "My own"  # her own template keeps its name

    ravi = await invited(world, RAVI, RAVI_WA, "Ravi K")  # a new person starts with the company's templates
    theirs = ScopedDB(raw, ravi["_id"])[EMAIL_TEMPLATES]
    assert sorted([t["key"] async for t in theirs.find({"shared": True})]) == ["quote", "renewal reminder"]

    assert await tenants_script.org_template_remove(raw, "acme", "renewal reminder template") == 2
    assert [t["key"] async for t in theirs.find({})] == ["quote"] and await mine.count_documents({"shared": True}) == 0
    for call in (tenants_script.org_template_add(raw, "nosuchorg", "a", "b", "c"),
                 tenants_script.org_template_add(raw, "acme", "", "b", "c"),
                 tenants_script.org_template_remove(raw, "acme", "never there")):
        with pytest.raises(ValueError):
            await call
