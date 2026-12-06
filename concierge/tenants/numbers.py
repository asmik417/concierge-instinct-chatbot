"""Which account may live on which WhatsApp number.

There are two numbers, and they must never be mixed up:

  the MD's number        WA_PHONE_NUMBER_ID. The MD's own concierge. Exactly ONE account may be on it.
                         We receive its messages from Meta and send on it ourselves.
  the employee number    EMPLOYEE_PHONE_NUMBER_ID. The front-desk bot's number. Every employee's
                         account lives here. The front-desk bot receives and sends; we only talk to the IT
                         bot (orchestrator/internal.py, channels/whatsapp/client.BridgeWhatsAppClient).

The rule is enforced three times, so one mistake cannot put an employee on the MD's number:
  1. here, whenever an account is created or moved (invite, scripts/tenants.py)
  2. in the registry: if the database ever holds two accounts on the MD's number, only the
     first one is served and the error is logged
  3. in the webhook: messages Meta delivers for the employee number are ignored (that number is the
     front-desk bot's), and the bridge refuses messages for any other number
"""

from concierge.platform.config import Settings
from concierge.platform.db import TENANTS


class NumberRuleError(ValueError):
    pass


def is_md_number(settings: Settings, phone_number_id: str | None) -> bool:
    return bool(phone_number_id) and phone_number_id == settings.wa_phone_number_id


def is_employee_number(settings: Settings, phone_number_id: str | None) -> bool:
    return bool(phone_number_id) and phone_number_id == settings.employee_phone_number_id


def employee_number(settings: Settings) -> str:
    """The number new employee accounts are placed on. Raises if it is not set up or is the MD's."""
    number = settings.employee_phone_number_id
    if not number:
        raise NumberRuleError("EMPLOYEE_PHONE_NUMBER_ID is not set, so employee accounts cannot be created yet")
    if is_md_number(settings, number):
        raise NumberRuleError("EMPLOYEE_PHONE_NUMBER_ID is the MD's number; employees must be on the front-desk bot's number")
    return number


async def check_placement(db, settings: Settings, phone_number_id: str | None, moving_slug: str | None = None) -> None:
    """Raise unless an account may be put on this number."""
    if not is_md_number(settings, phone_number_id):
        return
    holder = await db[TENANTS].find_one({"wa_phone_number_id": phone_number_id, "slug": {"$ne": moving_slug}})
    if holder is not None:
        raise NumberRuleError(f"that is the MD's number and it already has its one account ('{holder['slug']}'). "
                              "Nobody else can be placed on it.")
