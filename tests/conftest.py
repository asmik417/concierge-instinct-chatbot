"""Shared test fixtures. Nothing here talks to a real service.

- fake_db:     in-memory MongoDB (mongomock-motor) with our real indexes
- clock:       a fixed, movable clock (30 Nov 2026, 10:00 IST)
- wa_client:   FakeWhatsAppClient - collects what would have been sent
- deps / app:  the real FastAPI app wired to the fakes
- signed_post: posts a webhook body with a valid (or invalid) Meta signature
"""

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient
from pydantic import SecretStr

from pathlib import Path

from concierge.brain.classifier import FakeClassifier
from concierge.platform.config import Settings
from concierge.platform.db import CONTACTS, VIP_SENDERS, ensure_indexes
from concierge.platform.deps import Deps
from concierge.connectors.mail.outlook import FakeMailbox
from concierge.main import create_app
from concierge.channels.whatsapp.client import FakeWhatsAppClient
from concierge.channels.whatsapp.sender import WhatsAppSender
from concierge.tenants.scoped_db import ScopedDB

FIXTURES = Path(__file__).parent / "fixtures"

OUR_PHONE_ID = "111111111111111"
TEST_TENANT_ID = ObjectId("aaaaaaaaaaaaaaaaaaaaaaaa")
TEST_TENANT = {"_id": TEST_TENANT_ID, "slug": "test-client", "name": "Test Client"}
IT_BOT_PHONE_ID = "999999999999999"
MD_WA_ID = "919800000001"
STRANGER_WA_ID = "919800000999"
APP_SECRET = "test-app-secret-123"
VERIFY_TOKEN = "test-verify-token-123"


class MovableClock:
    """A clock tests can set or move forward."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


@pytest.fixture
def clock() -> MovableClock:
    # 30 Nov 2026, 10:00 IST == 04:30 UTC
    return MovableClock(datetime(2026, 11, 30, 4, 30, tzinfo=timezone.utc))


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,  # never read a real .env in tests
        app_env="dev",
        use_fakes=True,
        mongodb_uri=SecretStr("mongodb://fake"),
        wa_phone_number_id=OUR_PHONE_ID,
        wa_access_token=SecretStr("fake-token-xyz"),
        wa_app_secret=SecretStr(APP_SECRET),
        wa_verify_token=SecretStr(VERIFY_TOKEN),
        md_mailbox="md@example.com",
        max_important_messages=10,
        classify_batch_size=30,
    )


@pytest.fixture
async def fake_db():
    """One client's view of an in-memory database: rows are stamped and filtered by TEST_TENANT_ID,
    exactly as a real bot's database is. fake_db.raw is the whole database."""
    raw = AsyncMongoMockClient(tz_aware=True)["concierge_test"]
    await ensure_indexes(raw)
    return ScopedDB(raw, TEST_TENANT_ID)


@pytest.fixture
def wa_client() -> FakeWhatsAppClient:
    return FakeWhatsAppClient()


@pytest.fixture
async def md_contact(fake_db) -> dict:
    contact = {
        "_id": ObjectId(),
        "name": "Test MD",
        "roles": ["md"],
        "wa_id": MD_WA_ID,
        "active": True,
        "last_inbound_at": None,
        "last_digest_until": None,
    }
    await fake_db[CONTACTS].insert_one(contact)
    return contact


@pytest.fixture
def mailbox(clock) -> FakeMailbox:
    return FakeMailbox(FIXTURES / "emails.json", clock)


@pytest.fixture
def classifier() -> FakeClassifier:
    return FakeClassifier()


@pytest.fixture
async def vips(fake_db) -> None:
    """Test VIP list: one bank domain + one exact board address."""
    await fake_db[VIP_SENDERS].insert_many([
        {"match": "domain", "value": "bigbank.example", "label": "Bank: BigBank", "active": True},
        {"match": "email", "value": "chairman@board.example", "label": "Board: Chairman", "active": True},
        {"match": "email", "value": "inactive.vip@example.com", "label": "Old VIP", "active": False},
    ])


@pytest.fixture
def deps(settings, fake_db, wa_client, clock, mailbox, classifier) -> Deps:
    sender = WhatsAppSender(fake_db, wa_client, settings, clock)
    return Deps(settings=settings, db=fake_db, sender=sender, clock=clock, mailbox=mailbox, classifier=classifier,
                tenant=TEST_TENANT)


@pytest.fixture
async def http(deps):
    """An HTTP client talking to the real app in memory (no network)."""
    app = create_app(deps)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


# ---------- webhook body builders ----------

def text_message_body(text: str, wa_from: str = MD_WA_ID, phone_number_id: str = OUR_PHONE_ID,
                      wamid: str = "wamid.IN0001", timestamp: datetime | None = None,
                      context_wamid: str | None = None) -> dict:
    ts = int((timestamp or datetime(2026, 11, 30, 4, 30, tzinfo=timezone.utc)).timestamp())
    message = {"from": wa_from, "id": wamid, "timestamp": str(ts), "type": "text", "text": {"body": text}}
    if context_wamid:
        message["context"] = {"from": "910000000000", "id": context_wamid}  # a reply to one of our messages
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA_ID",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "910000000000", "phone_number_id": phone_number_id},
                    "contacts": [{"profile": {"name": "Someone"}, "wa_id": wa_from}],
                    "messages": [message],
                },
            }],
        }],
    }


def status_body(wamid: str, status: str, phone_number_id: str = OUR_PHONE_ID, errors: list | None = None) -> dict:
    st = {"id": wamid, "status": status, "timestamp": "1796011200", "recipient_id": MD_WA_ID}
    if errors:
        st["errors"] = errors
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "WABA_ID", "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "910000000000", "phone_number_id": phone_number_id},
            "statuses": [st],
        }}]}],
    }


def sign(raw: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


@pytest.fixture
def signed_post(http):
    async def _post(body: dict, secret: str = APP_SECRET, signature: str | None = None):
        raw = json.dumps(body).encode()
        headers = {"Content-Type": "application/json",
                   "X-Hub-Signature-256": signature if signature is not None else sign(raw, secret)}
        return await http.post("/webhook/whatsapp", content=raw, headers=headers)
    return _post
