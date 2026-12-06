"""Small time helpers. Everything is stored in UTC; IST is only for display and parsing."""

from collections.abc import Callable
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# A "clock" is any function that returns the current time as an aware UTC datetime.
# Production uses utc_now; tests pass a fixed clock so results are repeatable.
Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(dt: datetime) -> datetime:
    """Make sure a datetime is timezone-aware UTC (Mongo/fakes may return naive UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_local(dt: datetime, tz_name: str) -> datetime:
    return as_utc(dt).astimezone(ZoneInfo(tz_name))


def format_local(dt: datetime, tz_name: str) -> str:
    """e.g. 'Mon 25 Nov, 10:42' in the given timezone."""
    local = to_local(dt, tz_name)
    return f"{local:%a} {local.day} {local:%b}, {local:%H:%M}"
