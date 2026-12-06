"""Which emails did the inbox watcher flag as urgent? Uses MONGODB_URI from .env. Read-only.

    .venv/bin/python scripts/report_alerts.py                # today (IST)
    .venv/bin/python scripts/report_alerts.py 2026-12-05     # that IST day
    .venv/bin/python scripts/report_alerts.py --days 7       # the last 7 days

For each alert: when the email arrived, who sent it, the subject, why it was
flagged, the deadline, and what happened to it:
    would_send        a real alert (urgent alerts stay here while ALERTS_WHATSAPP=false)
    sent              delivered on WhatsApp
    held_window       his 24-hour window was closed; shown when he next writes
    held_quiet_hours  arrived in quiet hours from a non-VIP sender
    over_daily_cap    the day's alert cap was already used
Use it to judge the alerts: every wrong one is a reason to tighten the rules.
"""

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.platform.db import ALERTS  # noqa: E402
from concierge.platform.timeutil import format_local, to_local, utc_now  # noqa: E402
from scripts.report_day import day_bounds_utc  # noqa: E402
from scripts._client import open_client, pop_client  # noqa: E402


async def fetch_alerts(db, start: datetime, end: datetime) -> list[dict]:
    return await db[ALERTS].find({"created_at": {"$gte": start, "$lt": end}}).sort("created_at", 1).to_list(None)


def format_alert_row(alert: dict, tz_name: str) -> str:
    sender = alert.get("from_name") or alert.get("from_address") or "?"
    tags = [alert.get("kind", "urgent"), alert.get("delivery", "?")]
    if alert.get("vip"):
        tags.append("VIP")
    if alert.get("wa_status"):
        tags.append(f"whatsapp: {alert['wa_status']}")
    lines = [f"{format_local(alert['received_at'], tz_name)}  [{', '.join(tags)}]  ref {alert.get('ref')}",
             f"    From:    {sender} <{alert.get('from_address')}>",
             f"    Subject: {(alert.get('subject') or '')[:120]}"]
    if alert.get("deadline"):
        lines.append(f"    Deadline: {alert['deadline']}")
    if alert.get("reason"):
        lines.append(f"    Why:     {alert['reason']}")
    if alert.get("watch_note"):
        lines.append(f"    Watch:   {alert['watch_note']}")
    return "\n".join(lines)


def summary_line(alerts: list[dict]) -> str:
    counts: dict[str, int] = {}
    for a in alerts:
        counts[a.get("delivery", "?")] = counts.get(a.get("delivery", "?"), 0) + 1
    parts = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    return f"{len(alerts)} alert{'s' if len(alerts) != 1 else ''}" + (f" ({parts})" if parts else "")


def parse_args(argv: list[str], now: datetime, tz_name: str) -> tuple[datetime, datetime, str]:
    """-> (start, end, label). Raises ValueError on bad input."""
    if argv and argv[0] == "--days":
        days = int(argv[1])
        if not 1 <= days <= 365:
            raise ValueError("days must be 1 to 365")
        return now - timedelta(days=days), now, f"last {days} days"
    day = argv[0] if argv else f"{to_local(now, tz_name):%Y-%m-%d}"
    start, end = day_bounds_utc(day, tz_name)
    return start, end, f"{day} (IST)"


async def main(argv: list[str]) -> int:
    argv, slug = pop_client(argv)
    db, settings, tenant = await open_client(slug)
    print(f"client: {tenant['slug']}")
    try:
        start, end, label = parse_args(argv, utc_now(), settings.timezone)
    except (ValueError, IndexError):
        print(__doc__)
        return 1
    alerts = await fetch_alerts(db, start, end)
    print(f"=== Urgent-email alerts, {label}: {summary_line(alerts)} ===")
    print(f"(watcher {'ON' if settings.inbox_watch_enabled else 'OFF - set INBOX_WATCH_ENABLED=true'}, "
          f"WhatsApp alerts {'ON' if settings.alerts_whatsapp else 'off'}, cap {settings.alert_daily_cap}/day, "
          f"quiet {settings.alert_quiet_start}-{settings.alert_quiet_end})")
    for alert in alerts:
        print()
        print(format_alert_row(alert, settings.timezone))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
