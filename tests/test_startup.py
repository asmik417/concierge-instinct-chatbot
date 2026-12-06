"""build_deps() in REAL mode (no fakes), with an in-memory DB swapped in for Atlas.

the deployment guide step 4 starts the service with APP_ENV=dev before the number, Microsoft
and Anthropic settings exist; it must start and fail closed. Production must refuse.
"""

import pytest
from mongomock_motor import AsyncMongoMockClient
from pydantic import SecretStr

import concierge.main as main
from concierge.brain.classifier import ClaudeClassifier
from concierge.platform.config import Settings
from concierge.connectors.mail.outlook import GraphMailbox
from concierge.channels.whatsapp.client import WhatsAppCloudClient


@pytest.fixture(autouse=True)
def memory_db(monkeypatch):
    db = AsyncMongoMockClient(tz_aware=True)["startup_test"]
    monkeypatch.setattr(main, "connect", lambda settings: db)
    return db


def first_start_settings(**overrides) -> Settings:
    values = dict(
        _env_file=None, app_env="dev", use_fakes=False,
        mongodb_uri=SecretStr("mongodb+srv://x"), wa_app_id="222", wa_app_secret=SecretStr("app-secret-123"),
        wa_verify_token=SecretStr("verify-token-123"), wa_access_token=SecretStr("token-123456"),
        wa_phone_number_id="", wa_waba_id="",
    )
    values.update(overrides)
    return Settings(**values)


async def test_dev_starts_with_real_clients_while_settings_are_missing(memory_db):
    deps = await main.build_deps(first_start_settings())
    assert isinstance(deps.sender.client, WhatsAppCloudClient)
    assert deps.mailbox is None  # no MD_MAILBOX yet: the first client exists but has no mailbox connected
    assert deps.tenant["slug"] == "first-client" and deps.tenant["wa_phone_number_id"] is None
    await memory_db["tenants"].delete_many({})
    deps = await main.build_deps(first_start_settings(md_mailbox="md@example.com", wa_phone_number_id="123"))
    assert isinstance(deps.mailbox, GraphMailbox) and deps.settings.wa_phone_number_id == "123"
    assert isinstance(deps.classifier, ClaudeClassifier)
    assert "retention_ttl" in await memory_db["wa_messages"].index_information()


async def test_production_refuses_missing_settings():
    with pytest.raises(RuntimeError, match="WA_PHONE_NUMBER_ID"):
        await main.build_deps(first_start_settings(app_env="production"))


async def test_production_refuses_fakes():
    with pytest.raises(RuntimeError, match="USE_FAKES"):
        await main.build_deps(first_start_settings(app_env="production", use_fakes=True))
