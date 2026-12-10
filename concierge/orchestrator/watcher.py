"""The background loop: every few minutes, check the inbox of every bot that has the inbox watch on.

One bot's failure never stops the others: skills/email/alerts.watch_once catches its own
errors, and anything unexpected here is logged and the loop carries on. Each bot keeps
its own position (WatchState), in memory; after a restart a bot re-checks its last hour.
"""

import asyncio

from concierge.platform.logging_setup import log_event, set_tenant
from concierge.skills.email.alerts import WatchState, watch_once
from concierge.tenants.registry import BotSource


async def watch_all_once(bots: BotSource, states: dict) -> int:
    """One round over all bots. Returns how many inboxes were checked."""
    checked = 0
    for bot in await bots.active():
        slug = (bot.tenant or {}).get("slug")
        if not bot.settings.inbox_watch_enabled or bot.mailbox is None or not bot.settings.has_service("email"):
            continue
        set_tenant(slug)
        try:
            await watch_once(bot, states.setdefault(slug, WatchState()))
            checked += 1
        except Exception:
            log_event("inbox_watch_bot_failed", level="error", exc_info=True)
        finally:
            set_tenant(None)
    return checked


async def watch_forever(bots: BotSource, interval_seconds: int) -> None:
    interval = max(60, interval_seconds)
    states: dict = {}
    log_event("inbox_watch_started", interval_seconds=interval)
    while True:
        try:
            await watch_all_once(bots, states)
        except Exception:  # e.g. the database is briefly unreachable
            log_event("inbox_watch_round_failed", level="error", exc_info=True)
        await asyncio.sleep(interval)
