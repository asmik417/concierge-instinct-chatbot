"""The three web pages of "connect your mailbox" (tenants/onboarding.py has the rules).

    GET  /connect/{token}             our page: what is about to be connected, and one button
    POST /connect/{token}             uses the link up, sets the browser cookie, sends the browser to Microsoft
    GET  /auth/microsoft/callback     Microsoft sends the browser back here; we check and store

The pages are plain HTML with no scripts and no outside resources. Every response forbids
caching, framing and sending the address on as a referrer (the one-time token is in the URL).
Error pages never say why in detail: "expired or already used" covers every bad link.
"""

import html
import secrets

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from concierge.platform.logging_setup import log_event, set_tenant
from concierge.tenants import onboarding

router = APIRouter()

COOKIE = "concierge_connect"
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; "
                                "form-action 'self' https://login.microsoftonline.com"),
}
STYLE = ("body{font-family:system-ui,sans-serif;max-width:30rem;margin:3rem auto;padding:0 1.2rem;color:#1f2933;"
         "line-height:1.5}h1{font-size:1.3rem}button{font-size:1rem;padding:.7rem 1.2rem;border:0;border-radius:.4rem;"
         "background:#0b5cad;color:#fff;cursor:pointer}li{margin:.3rem 0}.box{background:#f3f5f7;padding:.8rem 1rem;"
         "border-radius:.4rem}.small{color:#52606d;font-size:.9rem}")

GONE = ("This link has expired or was already used",
        "<p>Send any message to your assistant on WhatsApp and it will give you a new link.</p>")
FAILED = {
    "wrong_account": ("That was a different Microsoft account",
                      "<p>You must sign in with the work email this link was made for. Nothing was connected.</p>"
                      "<p>Send any message to your assistant on WhatsApp to get a new link.</p>"),
    "wrong_tenant": ("That Microsoft account is not from your company",
                     "<p>Nothing was connected. Sign in with your work account.</p>"),
    "browser": ("Please finish in the same browser",
                "<p>The sign-in must be completed in the browser where you pressed the button. Nothing was connected.</p>"
                "<p>Send any message to your assistant on WhatsApp to get a new link.</p>"),
    "signin": ("The Microsoft sign-in was not completed",
               "<p>Nothing was connected. Send any message to your assistant on WhatsApp to try again. If Microsoft "
               "said an administrator must approve this app, please tell IT support.</p>"),
}


def page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,"
           f"initial-scale=1'><meta name=robots content=noindex><title>{html.escape(title)} - Concierge Instinct</title>"
           f"<style>{STYLE}</style></head><body><h1>{html.escape(title)}</h1>{body}</body></html>")
    return HTMLResponse(doc, status_code=status, headers=HEADERS)


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:2]}•••@{domain}" if domain else "your work email"


@router.get("/connect/{token}")
async def connect_page(token: str, request: Request):
    platform = request.app.state.platform
    found = await onboarding.peek_link(platform, token) if onboarding.login_ready(platform) else None
    if found is None:
        return page(GONE[0], GONE[1], 410)
    link, tenant = found
    body = (
        "<div class=box><p>You are about to connect</p><ul>"
        f"<li>the mailbox <b>{html.escape(mask_email(tenant['owner_email']))}</b></li>"
        f"<li>to the WhatsApp number <b>{html.escape(onboarding.mask_number(link.get('wa_id') or ''))}</b></li></ul></div>"
        "<p>After you sign in, the assistant on that WhatsApp number can <b>read your emails</b> and "
        "<b>send replies that you approve</b> in the chat.</p>"
        "<p><b>Only continue if that WhatsApp number is yours</b> and you asked for this link yourself. "
        "If someone else sent you this link, close this page.</p>"
        f"<form method=post action='/connect/{html.escape(token, quote=True)}'>"
        "<button type=submit>Sign in with Microsoft</button></form>"
        "<p class=small>You sign in on Microsoft's own page. Concierge Instinct never sees your password. "
        "You can undo this at any time by sending <b>disconnect mailbox</b> to the assistant.</p>")
    return page("Connect your mailbox", body)


@router.post("/connect/{token}")
async def connect_start(token: str, request: Request):
    started = await onboarding.start_signin(request.app.state.platform, token)
    if started is None:
        return page(GONE[0], GONE[1], 410)
    auth_uri, browser_secret = started
    response = RedirectResponse(auth_uri, status_code=303, headers=HEADERS)
    minutes = request.app.state.platform.settings.connect_link_minutes
    # Lax: the cookie must come back on Microsoft's top-level redirect to the callback, and nowhere else.
    response.set_cookie(COOKIE, browser_secret, max_age=minutes * 60, path="/auth/microsoft", secure=True,
                        httponly=True, samesite="lax")
    return response


@router.get("/auth/microsoft/callback")
async def microsoft_callback(request: Request):
    platform = request.app.state.platform
    outcome = await onboarding.finish_signin(platform, dict(request.query_params), request.cookies.get(COOKIE))
    if outcome.ok:
        await _tell_on_whatsapp(request, outcome)
        response = page("Your mailbox is connected",
                        f"<p><b>{html.escape(outcome.email)}</b> is now connected to your assistant.</p>"
                        "<p>You can close this page and go back to WhatsApp.</p>")
    else:
        title, body = FAILED.get(outcome.reason, GONE)
        response = page(title, body, 400 if outcome.reason in FAILED else 410)
    response.delete_cookie(COOKIE, path="/auth/microsoft")
    return response


async def _tell_on_whatsapp(request: Request, outcome) -> None:
    """Confirm in the chat too, so the person sees it happen where they asked (and would notice
    if a connection was made that they did not ask for)."""
    try:
        bot = await request.app.state.bots.for_tenant(outcome.tenant["_id"])
        if bot is None:
            return
        set_tenant(outcome.tenant.get("slug"))
        from concierge.platform.db import CONTACTS
        contact = await bot.db[CONTACTS].find_one({"roles": "md", "active": True})
        if contact:
            await bot.sender.send_text(contact, (
                f"✅ Your mailbox *{outcome.email}* is connected.\n"
                "Try: what should I read today?\n"
                "To undo this at any time, send: disconnect mailbox"))
    except Exception:
        log_event("mailbox_connected_notice_failed", level="warning", exc_info=True)
    finally:
        set_tenant(None)
