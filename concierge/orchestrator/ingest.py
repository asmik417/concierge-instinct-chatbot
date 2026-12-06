"""Taking in one WhatsApp message for one bot. Shared by the two ways a message can arrive:

  orchestrator/webhook.py    from Meta, for the MD's number
  orchestrator/internal.py   from the front-desk bot, for the employee number

Steps: store the row (a repeated message id is ignored), stop if the sender is not an active
contact of this account (stored as number + time + type only, never answered), otherwise start
the 24h window and hand the message to the router in the background.
"""

from fastapi import BackgroundTasks
from pymongo.errors import DuplicateKeyError

from concierge.channels.whatsapp.parser import InboundMessage
from concierge.orchestrator.router import handle_inbound
from concierge.platform.db import CONTACTS, WA_MESSAGES
from concierge.platform.deps import Deps
from concierge.platform.logging_setup import log_event, new_request_id
from concierge.tenants.people import find_allowed_contact


async def take_inbound_message(deps: Deps, msg: InboundMessage, background: BackgroundTasks) -> str:
    """-> "accepted" | "duplicate" | "stranger"."""
    request_id = new_request_id()
    contact = await find_allowed_contact(deps.db, msg.wa_from)
    now = deps.clock()

    # Every inbound row keeps: number, Meta timestamp, message type (+ wamid, needed to drop
    # Meta's retries). Only the MD's rows keep the message text. A stranger's text is never stored.
    row = {
        "wamid": msg.wamid,
        "direction": "in",
        "phone_number_id": msg.phone_number_id,
        "wa_from": msg.wa_from,
        "raw_type": msg.raw_type,
        "meta_timestamp": msg.timestamp,
        "allowed": contact is not None,
        "created_at": now,  # also drives the 1-year retention (TTL index)
    }
    if contact is None:
        row.update(status="ignored")
    else:
        row.update(
            wa_to=None,
            contact_id=contact["_id"],
            request_id=request_id,
            kind=msg.kind,
            text=msg.text,
            context_wamid=msg.context_wamid,  # which of our messages he replied to, if any
            status="received",
            status_history=[{"status": "received", "at": now}],
            updated_at=now,
        )
    try:
        await deps.db[WA_MESSAGES].insert_one(row)
    except DuplicateKeyError:
        log_event("wa_duplicate_ignored", wamid=msg.wamid)
        return "duplicate"

    if contact is None:
        # 5. stranger (or inactive contact): log and stop. Never reply.
        log_event("wa_stranger_ignored", level="warning", wa_from=msg.wa_from, wamid=msg.wamid)
        return "stranger"

    # 6. the MD: the 24h window starts at his message time (as Meta counts it)
    window_start = min(msg.timestamp, now)
    await deps.db[CONTACTS].update_one(
        {"_id": contact["_id"]}, {"$set": {"last_inbound_at": window_start, "updated_at": now}}
    )
    contact["last_inbound_at"] = window_start
    log_event("wa_inbound_md", wamid=msg.wamid, kind=msg.kind)
    background.add_task(handle_inbound, deps, contact, msg, request_id)
    return "accepted"
