"""VIP senders: always Important, whatever the AI says.

Two kinds of entries in the vip_senders collection:
  {"match": "email",  "value": "chairman@company.com"}  -> that exact address
  {"match": "domain", "value": "bigbank.example"}             -> anyone @bigbank.example or @*.bigbank.example

Matching uses the sender's ADDRESS only, never the display name, so an email
from "Chairman <random@gmail.com>" is not treated as VIP.
"""

from concierge.platform.db import VIP_SENDERS


class VipMatcher:
    def __init__(self, entries: list[dict]) -> None:
        self.emails: set[str] = set()
        self.domains: set[str] = set()
        for entry in entries:
            value = str(entry.get("value", "")).strip().lower()
            if not value:
                continue
            if entry.get("match") == "email":
                self.emails.add(value)
            elif entry.get("match") == "domain":
                self.domains.add(value.lstrip("@"))

    def is_vip(self, address: str | None) -> bool:
        address = (address or "").strip().lower()
        if "@" not in address:
            return False
        if address in self.emails:
            return True
        domain = address.rsplit("@", 1)[1]
        return any(domain == d or domain.endswith("." + d) for d in self.domains)


async def load_vip_matcher(db) -> VipMatcher:
    entries = await db[VIP_SENDERS].find({"active": True}).to_list(None)
    return VipMatcher(entries)
