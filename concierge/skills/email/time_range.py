"""Turns the MD's words into a time range, using IST calendar days.

    "today", "emails from today"      -> since 00:00 IST today
    "yesterday"                       -> 00:00 to 24:00 IST yesterday
    "since yesterday"                 -> since 00:00 IST yesterday
    "last 3 days", "past three days"  -> rolling 72 hours back from now
    "last 6 hours"                    -> rolling 6 hours
    "last week" / "past week"         -> rolling 7 days
    "this week"                       -> since Monday 00:00 IST
    "since monday" (any weekday)      -> since that weekday 00:00 IST
    anything else                     -> the default range (see default_range)

"what should I read today?" is NOT treated as "since midnight". It uses the
default (since the MD last asked, max 3 days), matching the flow diagram.
Ranges are capped at MAX_DAYS. All results are aware UTC datetimes.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from concierge.platform.timeutil import as_utc, format_local

MAX_DAYS = 31

NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "fourteen": 14, "fifteen": 15, "thirty": 30,
}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

TODAY_PATTERN = re.compile(
    r"^today\W*$"
    r"|\b(?:from|since|of|for)\s+today\b"
    r"|\btoday'?s\s+(?:e-?mails?|mails?)\b"
    r"|\b(?:e-?mails?|mails?)\s+(?:from\s+)?today\b"
)


@dataclass
class TimeRange:
    start: datetime  # aware UTC
    end: datetime  # aware UTC
    label: str  # shown to the MD, e.g. "Last 3 days"


def _midnight_local(now_utc: datetime, tz: ZoneInfo, days_back: int = 0) -> datetime:
    local = now_utc.astimezone(tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_back)
    return midnight.astimezone(ZoneInfo("UTC"))


def _words_to_numbers(text: str) -> str:
    for word, number in NUMBER_WORDS.items():
        text = re.sub(rf"\b{word}\b", str(number), text)
    return text


def parse_range(text: str, now_utc: datetime, tz_name: str) -> TimeRange | None:
    """Return the range the MD asked for, or None if the text names no range."""
    tz = ZoneInfo(tz_name)
    now_utc = as_utc(now_utc)
    t = _words_to_numbers((text or "").lower().strip())

    if re.search(r"\bsince\s+yesterday\b", t):
        return TimeRange(_midnight_local(now_utc, tz, 1), now_utc, "Since yesterday")
    if re.search(r"\byesterday\b", t):
        return TimeRange(_midnight_local(now_utc, tz, 1), _midnight_local(now_utc, tz, 0), "Yesterday")
    if TODAY_PATTERN.search(t):
        return TimeRange(_midnight_local(now_utc, tz, 0), now_utc, "Today")

    m = re.search(r"\b(?:last|past)?\s*(\d{1,3})\s*(?:hours?|hrs?)\b", t)
    if m:
        hours = int(m.group(1))
        capped = min(max(hours, 1), MAX_DAYS * 24)
        label = f"Last {capped} hours" if capped == hours else f"Last {MAX_DAYS} days (the maximum)"
        return TimeRange(now_utc - timedelta(hours=capped), now_utc, label)

    m = re.search(r"\b(?:last|past)?\s*(\d{1,3})\s*days?\b", t)
    if m:
        days = int(m.group(1))
        capped = min(max(days, 1), MAX_DAYS)
        if capped != days:
            label = f"Last {MAX_DAYS} days (the maximum)"
        else:
            label = "Last 24 hours" if capped == 1 else f"Last {capped} days"
        return TimeRange(now_utc - timedelta(days=capped), now_utc, label)

    if re.search(r"\b(?:last|past)\s+week\b", t):
        return TimeRange(now_utc - timedelta(days=7), now_utc, "Last 7 days")

    if re.search(r"\bthis\s+week\b", t):
        weekday = now_utc.astimezone(tz).weekday()  # Monday = 0
        return TimeRange(_midnight_local(now_utc, tz, weekday), now_utc, "This week")

    m = re.search(r"\bsince\s+(" + "|".join(WEEKDAYS) + r")\b", t)
    if m:
        target = WEEKDAYS.index(m.group(1))
        days_back = (now_utc.astimezone(tz).weekday() - target) % 7
        return TimeRange(_midnight_local(now_utc, tz, days_back), now_utc, f"Since {m.group(1).title()}")

    return None


def default_range(now_utc: datetime, tz_name: str, last_digest_until: datetime | None, mode: str) -> TimeRange:
    """The range used when the MD doesn't name one."""
    now_utc = as_utc(now_utc)
    if mode == "last_3d":
        return TimeRange(now_utc - timedelta(days=3), now_utc, "Last 3 days")
    if mode == "last_24h" or last_digest_until is None:
        return TimeRange(now_utc - timedelta(hours=24), now_utc, "Last 24 hours")

    # since_last_capped_3d
    three_days_ago = now_utc - timedelta(days=3)
    last = as_utc(last_digest_until)
    if last <= three_days_ago:
        return TimeRange(three_days_ago, now_utc, "Last 3 days")
    return TimeRange(last, now_utc, f"Since you last checked ({format_local(last, tz_name)})")


def resolve_range(text: str, now_utc: datetime, tz_name: str,
                  last_digest_until: datetime | None, default_mode: str) -> TimeRange:
    return parse_range(text, now_utc, tz_name) or default_range(now_utc, tz_name, last_digest_until, default_mode)
