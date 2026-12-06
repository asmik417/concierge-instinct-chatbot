"""One bot's bundle of objects ("dependencies").

There is one Deps per client bot, built by tenants/registry.py: its own database view
(only that client's rows), its own mailbox, WhatsApp sender, settings. Tests and the
local demo build their own Deps with fakes (fake DB, fake WhatsApp, fake mailbox,
fake classifier), so no real API is ever called from a test.
"""

from dataclasses import dataclass, field
from typing import Any

from concierge.platform.config import Settings
from concierge.platform.timeutil import Clock


@dataclass
class Deps:
    settings: Settings
    db: Any  # pymongo AsyncDatabase (or the in-memory fake in tests)
    sender: Any  # concierge.channels.whatsapp.sender.WhatsAppSender: the only way to send a message
    clock: Clock
    mailbox: Any = None  # concierge.connectors.mail.outlook.Mailbox      (Phase 1)
    classifier: Any = None  # concierge.brain.classifier.Classifier (Phase 1)
    claude: Any = None  # concierge.brain.claude.ClaudeClient  (Phase 2: the assistant; None = assistant off)
    # Phase 2: short email refs ("e3f9a2b1") -> Graph ids, for emails seen since the process started.
    # Older refs are resolved from email_index (which stores the same ref).
    email_refs: dict = field(default_factory=dict)
    tenant: dict | None = None  # the account this bot belongs to (tenants/registry.py); None in simple tests
    platform: Any = None  # tenants.registry.Platform: shared settings, real db, sign-in + vault (None in simple tests)
