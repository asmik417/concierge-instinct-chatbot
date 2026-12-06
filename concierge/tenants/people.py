"""Who may talk to the bot.

v1 rule: only an ACTIVE contact with role "md" gets replies. Everyone else is
ignored (and logged by the webhook). The same check runs again in sender.py
right before every send, so a bug elsewhere can't message a stranger.
"""

from concierge.platform.db import CONTACTS


def is_allowed(contact: dict | None) -> bool:
    return bool(contact) and contact.get("active") is True and "md" in (contact.get("roles") or [])


async def find_allowed_contact(db, wa_id: str) -> dict | None:
    """Return the MD contact for this WhatsApp id, or None if not allowed."""
    if not wa_id:
        return None
    contact = await db[CONTACTS].find_one({"wa_id": wa_id})
    return contact if is_allowed(contact) else None
