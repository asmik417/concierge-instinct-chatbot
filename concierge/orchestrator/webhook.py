"""WhatsApp webhook: GET = Meta's verify handshake, POST = incoming events.

POST steps, in order (each one can stop processing):
  1. Check X-Hub-Signature-256 (HMAC-SHA256 of the raw body with the app secret) -> 401 if bad
  2. Find the bot the event is for (tenants/registry.py): by the number it was sent to
     (metadata.phone_number_id) and, when clients share that number, by who sent it.
     An event for a number no active bot answers on is dropped.
     From here on everything uses that bot's own database view, mailbox and sender.
  3. Status updates -> update our outbound wa_messages rows
  4. Inbound messages -> store in wa_messages (unique wamid = Meta retries are ignored)
  5. Not the MD? -> stored as number + time + message type only (no text),
     status "ignored", logged, NO reply
  6. MD -> update the 24h window clock, then process in the background

We always answer 200 quickly (Meta retries slow or failed webhooks). The only
non-200 answers are a bad signature (401) and a database error (500), which
makes Meta retry later.
"""

import hashlib
import hmac
import json

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import PlainTextResponse

from concierge.platform.deps import Deps
from concierge.orchestrator.ingest import take_inbound_message
from concierge.platform.logging_setup import log_event, set_tenant
from concierge.tenants.numbers import is_employee_number
from concierge.channels.whatsapp.parser import InboundMessage, StatusUpdate, parse_webhook

router = APIRouter()


def signature_is_valid(app_secret: str, raw_body: bytes, header_value: str | None) -> bool:
    """Meta signs the exact raw body: header is 'sha256=<hex digest>'."""
    if not app_secret or not header_value or not header_value.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header_value.removeprefix("sha256="))


@router.get("/webhook/whatsapp")
async def verify(request: Request):
    settings = request.app.state.platform.settings
    params = request.query_params
    expected = settings.wa_verify_token.get_secret_value()
    if (
        params.get("hub.mode") == "subscribe"
        and expected
        and hmac.compare_digest(params.get("hub.verify_token", ""), expected)
    ):
        log_event("wa_webhook_verified")
        return PlainTextResponse(params.get("hub.challenge", ""))
    log_event("wa_webhook_verify_rejected", level="warning")
    raise HTTPException(status_code=403, detail="verification failed")


@router.post("/webhook/whatsapp")
async def receive(request: Request, background: BackgroundTasks):
    settings = request.app.state.platform.settings
    bots = request.app.state.bots
    raw = await request.body()

    # 1. signature (all numbers are on our one Meta app, so one app secret signs everything)
    if not signature_is_valid(settings.wa_app_secret.get_secret_value(), raw,
                              request.headers.get("X-Hub-Signature-256")):
        client_ip = request.client.host if request.client else None
        log_event("wa_webhook_bad_signature", level="warning", ip=client_ip)
        raise HTTPException(status_code=401, detail="bad signature")

    try:
        body = json.loads(raw)
    except ValueError:
        log_event("wa_webhook_bad_json", level="warning")
        return {"ok": True}

    for item in parse_webhook(body):
        if is_employee_number(settings, item.phone_number_id):
            # That number is the front-desk bot's. Its messages reach us only through the bridge
            # (orchestrator/internal.py), never from Meta directly, so this would be a double delivery.
            log_event("wa_event_for_employee_number_ignored", level="warning", phone_number_id=item.phone_number_id)
            continue
        # 2. which bot owns this number?
        if isinstance(item, StatusUpdate):
            deps: Deps | None = await bots.for_status(item.phone_number_id, item.wamid)
        else:
            deps = await bots.for_message(item.phone_number_id, item.wa_from)
        if deps is None:
            log_event("wa_event_other_number_ignored", level="debug", phone_number_id=item.phone_number_id)
            continue
        set_tenant((deps.tenant or {}).get("slug"))
        try:
            if isinstance(item, StatusUpdate):  # 3.
                await deps.sender.apply_status(item.wamid, item.status, item.timestamp, item.errors)
            elif isinstance(item, InboundMessage):  # 4-6.
                await take_inbound_message(deps, item, background)
        finally:
            set_tenant(None)

    return {"ok": True}
