"""Decides what to do with one message from the MD.

Phase 0: "ping" -> "pong" (proves the whole WhatsApp path works).
Phase 1: a digest request ("what should I read?", "yesterday", "last 3 days") -> email digest.
Phase 2: everything else -> the assistant (concierge/brain/assistant.py): questions about
         emails, "explain this", "summarise", follow-ups, replies to a card.
Phase 3a: "SEND" / "CANCEL" (typed, or the buttons under a draft) -> skills/email/drafts.py.
         Checked first and in code: the assistant can prepare a reply but never release it.

Routing rule (is_digest_request): a message is a digest request when it is one of
the known digest phrases, or when it names a time range and nothing else (at most
7 words, none of them a question word like "explain" or "summarise"). Everything
else goes to the assistant, which can still run the digest itself via its tool.

This runs in a background task after the webhook has already answered 200,
so it must never raise: any error is logged and the MD gets a short apology.
"""

import re

from concierge.platform.deps import Deps
from concierge.platform.logging_setup import log_event, set_request_id, set_tenant
from concierge.skills.email.time_range import parse_range
from concierge.channels.whatsapp.parser import InboundMessage

HELP_TEXT = (
    "I read your mailbox and tell you what matters.\n"
    "Try:\n"
    "• what should I read today?\n"
    "• emails from last 3 days\n"
    "• explain this (reply to one of my messages)\n"
    "• summarise the email from BigBank\n"
    "• who is waiting for my reply?\n"
    "• reply to him that Tuesday works (I show you the draft; it goes only when you say SEND)\n"
    "• tell me when Alex replies\n"
    "• lock (stops me at once, e.g. before lending your phone)"
)

HELP_NEW_EMAIL = "• write to rahul@example.com that the meeting is moved to Friday (a new email; same SEND rule)"

HELP_ATTACHMENTS = "• send the PDF from the insurer's mail to client@example.com (attaches a file from an email you received)"
HELP_TEMPLATES = "• save this as template renewal reminder / send the renewal reminder to client@example.com / my templates"

HELP_LANGUAGE = (
    "Hello sir 👋 I am your Bahasa translator and teacher.\n\n"
    "🔒 This number does translation only. Email and the concierge are switched off here and I do not read any "
    "mailbox. Those will come later on your separate business email, as you asked. "
    "What you type here is used only to translate and teach.\n\n"
    "Try:\n"
    "• how do I say: where is the meeting tomorrow\n"
    "• paste any Bahasa text to get the English\n"
    "• lesson (today's 5 new words)\n"
    "• quiz (test yourself)"
)

DIGEST_PHRASES = re.compile(
    r"^(?:please\s+|pls\s+)?(?:"
    r"what should i read(?: today| now)?"
    r"|what(?:'s| is) new"
    r"|anything (?:new|important)"
    r"|(?:check|show|read|get)(?: me)?(?: my)? (?:inbox|mails?|e-?mails?)"
    r"|my (?:mails?|e-?mails?|inbox)"
    r"|(?:inbox|digest|summary|update|mails?|e-?mails?)"
    r")\W*$"
)
QUESTION_WORDS = re.compile(
    r"\b(?:explain|summari[sz]e|summary of|what did|what does|what do|what is|what are|who|why|how|which|"
    r"mean|said|says|about|tell me|find|search|open|show me the|reply|draft|respond|write|compose|attach|templates?|save|translate|watch|alert|notify|let me know|when|"
    r"lesson|words?|quiz|bahasa|indonesian?|teach|learn|say|meaning)\b"
)


def is_digest_request(text: str) -> bool:
    lowered = " ".join((text or "").lower().split())
    if not lowered:
        return False
    if DIGEST_PHRASES.match(lowered):
        return True
    if QUESTION_WORDS.search(lowered):
        return False
    return parse_range(lowered, now_utc=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
                       tz_name="UTC") is not None and len(lowered.split()) <= 7


async def handle_inbound(deps: Deps, contact: dict, message: InboundMessage, request_id: str) -> None:
    set_request_id(request_id)
    set_tenant((deps.tenant or {}).get("slug"))  # this runs as a background task: tag its log lines
    try:
        # He just wrote, so his 24h window is open: first show any alerts that were held while it was closed.
        from concierge.skills.email.alerts import deliver_held

        if deps.mailbox is not None and deps.settings.has_service("email"):  # never to a locked or unconnected account
            await deliver_held(deps, contact)
        await _route(deps, contact, message)
    except Exception:
        log_event("conversation_failed", level="error", exc_info=True)
        await deps.sender.send_text(contact, "Sorry, something went wrong on my side. Please try again in a minute.")


async def _route(deps: Deps, contact: dict, message: InboundMessage) -> None:
    text = (message.text or "").strip()
    lowered = text.lower()

    if message.kind == "other" or not text:
        await deps.sender.send_text(contact, "I can only read text messages for now.")
        return

    if lowered == "ping":
        await deps.sender.send_text(contact, "pong")
        return

    email_on = deps.settings.has_service("email")
    if not email_on:
        # A language-only account: no mailbox is read, no sign-in is offered, and the email commands
        # (lock, disconnect, SEND, the digest) do not exist. Everything goes to the language assistant.
        if lowered in {"help", "hi", "hello", "?"}:
            await deps.sender.send_text(contact, HELP_LANGUAGE)
            return
        from concierge.brain.assistant import answer

        log_event("assistant_requested", quoted=bool(message.context_wamid), chars=len(text), service="language")
        await answer(deps, contact, message)
        return

    if lowered in {"lock", "lock assistant"} and deps.platform is not None and not (deps.tenant or {}).get("locked"):
        from concierge.tenants.onboarding import lock

        own = any(b.get("auth") == "delegated" for b in deps.tenant.get("mailboxes") or [])
        await lock(deps.platform, deps.tenant, by="chat")
        await deps.sender.send_text(contact, "🔒 Locked. I will not read or show anything until it is unlocked.\n" + (
            "To unlock, write to me and sign in with Microsoft again." if own else "Ask IT support to unlock it."))
        return

    if lowered == "disconnect mailbox":
        from concierge.tenants.onboarding import disconnect

        done = deps.platform is not None and await disconnect(deps.platform, deps.tenant)
        await deps.sender.send_text(contact, (
            "Done. I have deleted your Microsoft sign-in and can no longer read your mailbox. "
            "Write to me again whenever you want to reconnect.") if done else
            "There is no personal Microsoft sign-in on this account to disconnect.")
        return

    if deps.mailbox is None:
        # No working mailbox: an invited person gets a one-time "sign in with Microsoft" link.
        from concierge.tenants.onboarding import connect_message

        text, link = await connect_message(deps.platform, deps.tenant or {}, contact)
        if link:
            await deps.sender.send_link_button(contact, text, link, "Microsoft sign-in")
        else:
            await deps.sender.send_text(contact, text)
        return

    if lowered in {"help", "hi", "hello", "?"}:
        st = deps.settings
        extra = [HELP_NEW_EMAIL] if st.new_email_enabled else []
        extra += [HELP_ATTACHMENTS] if st.new_email_enabled and st.email_attachments_enabled else []
        extra += [HELP_TEMPLATES] if st.email_templates_enabled else []
        await deps.sender.send_text(contact, "\n".join([HELP_TEXT] + extra)
                                    + ("\n\n" + HELP_LANGUAGE if st.has_service("language") else ""))
        return

    # Phase 3a: the MD's confirmation of a reply draft. Matched in code, so only his own
    # exact words (or the Send / Cancel buttons) can release or discard a draft.
    from concierge.skills.email import drafts

    action = drafts.command(text)
    if action == "send":
        await drafts.confirm_send(deps, contact, confirm_wamid=message.wamid)
        return
    if action == "cancel" and await drafts.cancel(deps, contact):
        return

    if is_digest_request(text):
        # Phase 1: the email digest. Imported here so Phase 0 runs without Phase 1 parts.
        from concierge.skills.email.digest import run_digest
        from concierge.skills.email.time_range import resolve_range

        time_range = resolve_range(
            text,
            now_utc=deps.clock(),
            tz_name=deps.settings.timezone,
            last_digest_until=contact.get("last_digest_until"),
            default_mode=deps.settings.default_lookback,
        )
        log_event("digest_requested", range_label=time_range.label,
                  start=time_range.start.isoformat(), end=time_range.end.isoformat())
        await run_digest(deps, contact, time_range)
        return

    # Phase 2: a question or a follow-up
    from concierge.brain.assistant import answer

    log_event("assistant_requested", quoted=bool(message.context_wamid), chars=len(text))
    await answer(deps, contact, message)
