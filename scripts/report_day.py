"""What did the bot say to the MD on a given day? Uses MONGODB_URI from .env. Read-only.

    .venv/bin/python scripts/report_day.py 2026-11-14            # MD conversation, IST day
    .venv/bin/python scripts/report_day.py 2026-11-14 --all      # also strangers (number + type only)

Prints every WhatsApp message in and out (time in IST, status), then the
Claude calls of that day with tokens and estimated cost. Data older than
RETENTION_DAYS (default 1 year) has been deleted automatically.
"""

import asyncio
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from concierge.platform.db import AGENT_RUNS, WA_MESSAGES  # noqa: E402
from concierge.platform.timeutil import as_utc, to_local  # noqa: E402
from scripts._client import open_client, pop_client  # noqa: E402


def day_bounds_utc(day: str, tz_name: str) -> tuple[datetime, datetime]:
    """'2026-11-14' -> (00:00 IST that day, 00:00 IST next day), as aware UTC."""
    d = date.fromisoformat(day)
    start_local = datetime.combine(d, time(0, 0), tzinfo=ZoneInfo(tz_name))
    utc = ZoneInfo("UTC")
    return start_local.astimezone(utc), (start_local + timedelta(days=1)).astimezone(utc)


async def fetch_day(db, start: datetime, end: datetime, include_strangers: bool = False) -> tuple[list, list]:
    query: dict = {"created_at": {"$gte": start, "$lt": end}}
    if not include_strangers:
        query["allowed"] = True
    messages = await db[WA_MESSAGES].find(query).sort("created_at", 1).to_list(None)
    runs = await db[AGENT_RUNS].find({"created_at": {"$gte": start, "$lt": end}}).sort("created_at", 1).to_list(None)
    return messages, runs


def format_message(row: dict, tz_name: str) -> str:
    when = to_local(as_utc(row["created_at"]), tz_name).strftime("%H:%M:%S")
    if not row.get("allowed"):
        return f"{when}  ⛔ stranger {row.get('wa_from')}  ({row.get('raw_type')}, ignored, text not stored)"
    arrow = "MD  →" if row.get("direction") == "in" else "BOT →"
    text = (row.get("text") or "").replace("\n", " / ")
    if row.get("kind") == "interactive_cta":
        text += "  [Open in Outlook]"
    status = row.get("status", "")
    return f"{when}  {arrow} {text[:150]}   ({status})"


def format_runs(runs: list[dict]) -> list[str]:
    if not runs:
        return ["No Claude calls."]
    lines = []
    total = 0.0
    for r in runs:
        u = r.get("usage") or {}
        cost = r.get("cost_usd") or 0.0
        total += cost
        lines.append(f"  {r.get('purpose'):9} {r.get('model'):20} {r.get('status'):8} "
                     f"in {u.get('input_tokens', 0):>6} out {u.get('output_tokens', 0):>5} "
                     f"cache-read {u.get('cache_read_input_tokens', 0):>6}  ${cost:.5f}  "
                     f"emails {len(r.get('email_graph_ids') or [])}")
    lines.append(f"  total estimated cost: ${total:.5f}")
    return lines


async def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    argv, slug = pop_client(argv)
    db, settings, tenant = await open_client(slug)
    start, end = day_bounds_utc(argv[0], settings.timezone)
    messages, runs = await fetch_day(db, start, end, include_strangers="--all" in argv)
    print(f"client: {tenant['slug']}")

    print(f"=== {argv[0]} (IST) - {len(messages)} WhatsApp messages ===")
    for row in messages:
        print(format_message(row, settings.timezone))
    print(f"\n=== Claude calls: {len(runs)} ===")
    print("\n".join(format_runs(runs)))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
