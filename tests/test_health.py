"""GET /health: ok / warn / down, and never leaks secrets."""

from datetime import timedelta

import httpx
import pytest
from pydantic import SecretStr

from concierge.main import create_app
from tests.conftest import APP_SECRET


async def test_health_ok(http, settings, clock):
    settings.mail_client_secret_expires = clock().date() + timedelta(days=400)
    # fakes mode: only Mongo + WhatsApp settings are required, and the fixture sets them
    r = await http.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["db"] == "ok" and body["warnings"] == []
    assert body["graph_secret_days_left"] == 400


async def test_health_warns_before_graph_secret_expires(http, settings, clock):
    settings.mail_client_secret_expires = clock().date() + timedelta(days=20)
    body = (await http.get("/health")).json()
    assert body["status"] == "warn"
    assert "Graph client secret expires in 20 days" in body["warnings"]


async def test_health_warns_about_missing_settings(http, settings):
    settings.wa_phone_number_id = ""
    settings.wa_access_token = SecretStr("replace-me")
    body = (await http.get("/health")).json()
    assert body["status"] == "warn"
    assert "WA_PHONE_NUMBER_ID" in body["warnings"][0] and "WA_ACCESS_TOKEN" in body["warnings"][0]


async def test_health_real_mode_also_needs_graph_and_anthropic(http, settings):
    settings.use_fakes = False
    body = (await http.get("/health")).json()
    missing = body["warnings"][0]
    for name in ("MS_TENANT_ID", "MAIL_CLIENT_ID", "MAIL_CLIENT_SECRET", "ANTHROPIC_API_KEY"):
        assert name in missing


class BrokenDB:
    async def command(self, name):
        raise ConnectionError("no route to Atlas")


@pytest.fixture
async def http_broken_db(deps):
    deps.db = BrokenDB()
    app = create_app(deps)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client


async def test_health_db_down_is_503(http_broken_db):
    r = await http_broken_db.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "down" and body["db"].startswith("down: ConnectionError")


async def test_health_never_contains_secrets(http):
    text = (await http.get("/health")).text
    assert APP_SECRET not in text and "fake-token-xyz" not in text
