"""The private door between the front-desk bot and Concierge Instinct. Same machine only.

The front-desk bot owns the employee number: it receives every message from Meta and is the only
program that sends on it. For an employee's concierge it calls us here, and we answer through
its send endpoint (channels/whatsapp/client.BridgeWhatsAppClient).

    POST /internal/invite        {"phone", "email", "name"}
        An employee asked to connect the concierge. The front-desk bot has verified the email through
        its own Microsoft sign-in. Creates the account on the employee number.
        -> {"status": "invited" | "already_invited" | "not_eligible" | "refused"}

    POST /internal/wa/inbound    {"from", "id", "timestamp", "type", "text", "context_id"}
        One WhatsApp message from an employee, meant for the concierge.
        -> {"status": "accepted"}      we are handling it; replies arrive through the send endpoint
           {"status": "duplicate"}     already seen this message id
           {"status": "not_connected"} this person has no concierge account: the front-desk bot should answer itself

    POST /internal/wa/status     {"id", "status", "timestamp", "errors"}
        Meta's delivery status (sent / delivered / read / failed) for a message we sent through the front-desk bot.

Every call is refused unless: INTERNAL_API_SECRET is set (32+ characters) and the caller is on
this machine (else 404, as if the page did not exist), and the X-Concierge-Secret header matches (else 403).
Being invited gives no access by itself: the person must still sign in with Microsoft as that exact email.
"""

import hmac
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from concierge.channels.whatsapp.parser import InboundMessage
from concierge.orchestrator.ingest import take_inbound_message
from concierge.platform.logging_setup import log_event, set_tenant
from concierge.tenants import onboarding
from concierge.tenants.numbers import NumberRuleError

router = APIRouter()
LOCAL = {"127.0.0.1", "::1"}
TEXT_KINDS = {"text": "text", "button": "button", "interactive": "interactive"}


def _guard(request: Request):
    """Returns the platform, or raises: 404 if the door is closed or the caller is not local, 403 on a wrong secret."""
    platform = request.app.state.platform
    secret = platform.settings.internal_api_secret.get_secret_value()
    caller = request.client.host if request.client else ""
    if len(secret) < 32 or caller not in LOCAL:
        raise HTTPException(status_code=404)
    if not hmac.compare_digest(request.headers.get("X-Concierge-Secret", ""), secret):
        log_event("internal_bad_secret", level="warning", path=request.url.path)
        raise HTTPException(status_code=403)
    return platform


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expected a JSON object")
    return body


def _when(value) -> datetime:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return datetime.now(timezone.utc)


@router.post("/internal/invite")
async def invite(request: Request):
    platform = _guard(request)
    body = await _json(request)
    if "phone" not in body or "email" not in body:
        raise HTTPException(status_code=400, detail="expected JSON with phone, email and name")
    phone, email, name = str(body["phone"]), str(body["email"]), str(body.get("name") or "")
    org = await onboarding.org_for_email(platform.db, email)
    if org is None:
        return {"status": "not_eligible"}  # this company does not have the concierge
    try:
        tenant = await onboarding.invite(platform, org["slug"], phone, email, name)
    except NumberRuleError as exc:
        return {"status": "already_invited" if "already" in str(exc) else "refused", "detail": str(exc)}
    return {"status": "invited", "account": tenant["slug"]}


@router.post("/internal/wa/inbound")
async def inbound(request: Request, background: BackgroundTasks):
    platform = _guard(request)
    body = await _json(request)
    number = platform.settings.employee_phone_number_id
    wa_from, wamid = str(body.get("from") or ""), str(body.get("id") or "")
    if not number or not wa_from or not wamid:
        raise HTTPException(status_code=400, detail="expected from and id; EMPLOYEE_PHONE_NUMBER_ID must be set")
    # The bridge serves the employee number only. It cannot reach the MD's account.
    bot = await request.app.state.bots.for_message(number, wa_from)
    raw_type = str(body.get("type") or "text")
    message = InboundMessage(phone_number_id=number, wamid=wamid, wa_from=wa_from, timestamp=_when(body.get("timestamp")),
                             kind=TEXT_KINDS.get(raw_type, "other"), text=str(body.get("text") or ""), raw_type=raw_type,
                             context_wamid=str(body["context_id"]) if body.get("context_id") else None)
    if bot is None:
        return {"status": "not_connected"}
    set_tenant((bot.tenant or {}).get("slug"))
    try:
        result = await take_inbound_message(bot, message, background)
    finally:
        set_tenant(None)
    return {"status": "not_connected" if result == "stranger" else result}


@router.post("/internal/wa/status")
async def status(request: Request):
    platform = _guard(request)
    body = await _json(request)
    wamid, new_status = str(body.get("id") or ""), str(body.get("status") or "")
    if not wamid or not new_status:
        raise HTTPException(status_code=400, detail="expected id and status")
    bot = await request.app.state.bots.for_status(platform.settings.employee_phone_number_id, wamid)
    if bot is None:
        return {"status": "unknown"}
    await bot.sender.apply_status(wamid, new_status, _when(body.get("timestamp")), body.get("errors") or [])
    return {"status": "ok"}
