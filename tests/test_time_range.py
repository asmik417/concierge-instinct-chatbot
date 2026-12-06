"""Phase 1: the MD's words -> time ranges, using IST calendar days."""

from datetime import datetime, timedelta, timezone

from concierge.skills.email.time_range import default_range, parse_range, resolve_range

IST = "Asia/Kolkata"
# Monday 30 Nov 2026, 10:00 IST == 04:30 UTC
NOW = datetime(2026, 11, 30, 4, 30, tzinfo=timezone.utc)
IST_MIDNIGHT_TODAY_UTC = datetime(2026, 11, 29, 18, 30, tzinfo=timezone.utc)  # 30 Nov 00:00 IST


def test_today_is_since_ist_midnight_not_utc_midnight():
    r = parse_range("emails from today", NOW, IST)
    assert r.start == IST_MIDNIGHT_TODAY_UTC and r.end == NOW and r.label == "Today"


def test_today_just_after_ist_midnight():
    # 30 Nov 02:00 IST == 29 Nov 20:30 UTC. UTC date is still the 29th, but "today" in IST is the 30th.
    early = datetime(2026, 11, 29, 20, 30, tzinfo=timezone.utc)
    r = parse_range("today", early, IST)
    assert r.start == IST_MIDNIGHT_TODAY_UTC


def test_yesterday_is_full_ist_day():
    r = parse_range("yesterday", NOW, IST)
    assert r.start == IST_MIDNIGHT_TODAY_UTC - timedelta(days=1)
    assert r.end == IST_MIDNIGHT_TODAY_UTC


def test_since_yesterday_runs_until_now():
    r = parse_range("anything since yesterday?", NOW, IST)
    assert r.start == IST_MIDNIGHT_TODAY_UTC - timedelta(days=1) and r.end == NOW


def test_last_3_days_is_rolling():
    for text in ["emails from last 3 days", "past three days", "last 3 days please", "3 days"]:
        r = parse_range(text, NOW, IST)
        assert r.start == NOW - timedelta(days=3), text
        assert r.label == "Last 3 days"


def test_last_hours():
    r = parse_range("last 6 hours", NOW, IST)
    assert r.start == NOW - timedelta(hours=6) and r.label == "Last 6 hours"


def test_big_ranges_are_capped():
    r = parse_range("last 90 days", NOW, IST)
    assert r.start == NOW - timedelta(days=31) and "maximum" in r.label


def test_since_weekday():
    # 30 Nov 2026 is a Monday -> "since friday" = Fri 27 Nov 00:00 IST
    r = parse_range("since friday", NOW, IST)
    assert r.start == IST_MIDNIGHT_TODAY_UTC - timedelta(days=3)


def test_this_week_starts_monday_ist():
    r = parse_range("this week", NOW, IST)
    assert r.start == IST_MIDNIGHT_TODAY_UTC  # today is Monday


def test_what_should_i_read_today_uses_default_not_midnight():
    assert parse_range("What should I read today?", NOW, IST) is None
    r = resolve_range("What should I read today?", NOW, IST, last_digest_until=None,
                      default_mode="since_last_capped_3d")
    assert r.start == NOW - timedelta(hours=24) and r.label == "Last 24 hours"


def test_default_since_last_check():
    last = NOW - timedelta(hours=5)
    r = default_range(NOW, IST, last, "since_last_capped_3d")
    assert r.start == last and r.label.startswith("Since you last checked (Mon 30 Nov, 05:00")


def test_default_capped_at_3_days():
    r = default_range(NOW, IST, NOW - timedelta(days=10), "since_last_capped_3d")
    assert r.start == NOW - timedelta(days=3) and r.label == "Last 3 days"


def test_default_first_time_is_24h():
    r = default_range(NOW, IST, None, "since_last_capped_3d")
    assert r.start == NOW - timedelta(hours=24)
