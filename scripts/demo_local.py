"""Local demo: the full Phase 1 flow with fakes, printed like a WhatsApp chat.

    .venv/bin/python scripts/demo_local.py

What is real: the FastAPI app, webhook signature check, phone-number filter,
allowlist, dedupe, sender gate, time ranges, VIP logic, digest, message formats.
What is fake: MongoDB (in memory), WhatsApp (nothing leaves your machine),
the mailbox (tests/fixtures/emails.json), the classifier (keyword rules, no Claude).
No network calls are made and no .env is read.
"""

import asyncio
import hashlib
import hmac
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from bson import ObjectId  # noqa: E402
from mongomock_motor import AsyncMongoMockClient  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from concierge.brain.classifier import FakeClassifier  # noqa: E402
from concierge.platform.config import Settings  # noqa: E402
from concierge.platform.db import CONTACTS, VIP_SENDERS, WA_MESSAGES, ensure_indexes  # noqa: E402
from concierge.platform.deps import Deps  # noqa: E402
from concierge.connectors.mail.outlook import FakeMailbox  # noqa: E402
from concierge.platform.logging_setup import setup_logging  # noqa: E402
from concierge.main import create_app  # noqa: E402
from concierge.platform.timeutil import utc_now  # noqa: E402
from concierge.channels.whatsapp.client import FakeWhatsAppClient  # noqa: E402
from concierge.channels.whatsapp.sender import WhatsAppSender  # noqa: E402

PHONE_ID = "111111111111111"
APP_SECRET = "demo-app-secret"
MD = "919800000001"
STRANGER = "919800000999"

BOLD, DIM, GREEN, RESET = "\033[1m", "\033[2m", "\033[32m", "\033[0m"


def render(payload: dict) -> str:
    """Show one outgoing WhatsApp payload the way the MD would see it."""
    if payload["type"] == "text":
        body = payload["text"]["body"]
        button = ""
    else:
        body = payload["interactive"]["body"]["text"]
        params = payload["interactive"]["action"]["parameters"]
        url = params["url"]
        short = url if len(url) <= 60 else url[:57] + "..."
        button = f"\n      {GREEN}[ {params['display_text']} ]{RESET} {DIM}-> {short}{RESET}"
    body = body.replace("*", "")  # WhatsApp shows *x* as bold; keep the terminal simple
    lines = body.splitlines() or [""]
    return "  🤖 " + "\n     ".join(lines) + button


async def main() -> None:
    setup_logging("CRITICAL")  # keep the demo output clean; logs are JSON lines in real runs

    settings = Settings(
        _env_file=None, app_env="dev", use_fakes=True,
        wa_phone_number_id=PHONE_ID, wa_app_secret=SecretStr(APP_SECRET),
        wa_verify_token=SecretStr("demo-verify"), wa_access_token=SecretStr("demo-token"),
        md_mailbox="md@example.com",
    )
    db = AsyncMongoMockClient(tz_aware=True)["concierge_demo"]
    await ensure_indexes(db)
    await db[CONTACTS].insert_one({"_id": ObjectId(), "name": "MD", "roles": ["md"], "wa_id": MD, "active": True})
    await db[VIP_SENDERS].insert_many([
        {"match": "domain", "value": "bigbank.example", "label": "Bank: BigBank", "active": True},
        {"match": "email", "value": "chairman@board.example", "label": "Board: Chairman", "active": True},
    ])

    wa = FakeWhatsAppClient()
    deps = Deps(settings=settings, db=db, sender=WhatsAppSender(db, wa, settings, utc_now), clock=utc_now,
                mailbox=FakeMailbox(ROOT / "tests" / "fixtures" / "emails.json", utc_now),
                classifier=FakeClassifier())
    app = create_app(deps)

    counter = 0

    async def whatsapp_message(http: httpx.AsyncClient, wa_from: str, text: str, phone_id: str = PHONE_ID) -> None:
        nonlocal counter
        counter += 1
        body = {"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [{
            "field": "messages", "value": {
                "metadata": {"phone_number_id": phone_id},
                "messages": [{"from": wa_from, "id": f"wamid.DEMO{counter}", "type": "text",
                              "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                              "text": {"body": text}}]}}]}]}
        raw = json.dumps(body).encode()
        sig = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        before = len(wa.sent)
        who = "MD" if wa_from == MD else f"stranger {wa_from}"
        where = "" if phone_id == PHONE_ID else f" {DIM}(to another phone number){RESET}"
        print(f"\n{BOLD}👤 {who}:{RESET} {text}{where}")
        await http.post("/webhook/whatsapp", content=raw, headers={"X-Hub-Signature-256": sig})
        new = wa.sent[before:]
        if not new:
            print(f"  {DIM}(no reply){RESET}")
        for payload in new:
            print(render(payload))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://demo") as http:
        print(f"{BOLD}=== MD Email Assistant - local demo (fakes only) ==={RESET}")
        await whatsapp_message(http, MD, "ping")
        await whatsapp_message(http, MD, "What should I read today?")
        await whatsapp_message(http, MD, "what should I read?")
        await whatsapp_message(http, MD, "emails from last 3 days")
        await whatsapp_message(http, STRANGER, "hi, what's in the MD's inbox?")
        await whatsapp_message(http, MD, "ping", phone_id="999999999999999")

    ignored = await db[WA_MESSAGES].count_documents({"allowed": False})
    total = await db[WA_MESSAGES].count_documents({})
    print(f"\n{DIM}wa_messages rows: {total} (stranger messages logged as ignored: {ignored}). "
          f"Nothing was sent anywhere - FakeWhatsAppClient collected {len(wa.sent)} payloads.{RESET}")


if __name__ == "__main__":
    asyncio.run(main())
