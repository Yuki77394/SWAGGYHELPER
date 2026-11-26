"""UTC → IST display conversion for the bot's timestamps.

Telegram runs on UTC; everything STORED stays UTC (jobs, schedules,
audit rows, delivery records).  What the USER SEES — the startup
message and every logger/activity message — must be Indian Standard
Time (Asia/Kolkata, UTC+05:30), converted with a proper timezone-aware
``.astimezone(IST)`` (the project's shared definition in
``utils.schedule_time``), never manual "+5:30" arithmetic.

The user's reference example is the primary test case:
    UTC  26 Nov 2026, 19:56:23   →   IST  27 Nov 2026, 01:26:23 AM
(the date AND time both come from the CONVERTED datetime — this
 crosses IST midnight).
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

import SWAGGYMUSIC.utils.logger as logger_mod
from SWAGGYMUSIC.utils.schedule_time import IST

pytestmark = pytest.mark.asyncio


def _pin_clock(monkeypatch, utc_dt: datetime) -> None:
    """Pin ``_format_timestamp``'s clock to a fixed UTC instant.

    The stub keeps the REAL ``datetime`` type behaviour (astimezone,
    comparisons) and only overrides ``now()`` — the conversion under
    test stays the production code path.
    """
    real_datetime = datetime

    class _FixedDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return utc_dt if tz is None else utc_dt.astimezone(tz)

    monkeypatch.setattr(logger_mod, "datetime", _FixedDatetime)


# ---------------------------------------------------------------------------
# The conversions — including every midnight / boundary case
# ---------------------------------------------------------------------------

class TestUtcToIstConversion:
    def test_user_reference_example_crosses_midnight(self, monkeypatch):
        """The exact reported case: 26 Nov 2026 19:56:23 UTC is
        01:26:23 AM on 27 Nov — the NEXT calendar day in IST."""
        _pin_clock(monkeypatch, datetime(2026, 11, 26, 19, 56, 23,
                                         tzinfo=timezone.utc))
        assert logger_mod._format_timestamp() == (
            "27 Nov 2026, 01:26:23 AM IST"
        )

    def test_day_start_utc_is_morning_ist(self, monkeypatch):
        _pin_clock(monkeypatch, datetime(2026, 11, 26, 0, 0, 0,
                                         tzinfo=timezone.utc))
        assert logger_mod._format_timestamp() == (
            "26 Nov 2026, 05:30:00 AM IST"
        )

    def test_noon_ist_comes_from_06_30_utc(self, monkeypatch):
        _pin_clock(monkeypatch, datetime(2026, 11, 26, 6, 30, 0,
                                         tzinfo=timezone.utc))
        assert logger_mod._format_timestamp() == (
            "26 Nov 2026, 12:00:00 PM IST"
        )

    def test_afternoon_utc_is_evening_ist(self, monkeypatch):
        _pin_clock(monkeypatch, datetime(2026, 11, 26, 12, 0, 0,
                                         tzinfo=timezone.utc))
        assert logger_mod._format_timestamp() == (
            "26 Nov 2026, 05:30:00 PM IST"
        )

    def test_one_second_before_ist_midnight(self, monkeypatch):
        _pin_clock(monkeypatch, datetime(2026, 11, 26, 18, 29, 59,
                                         tzinfo=timezone.utc))
        assert logger_mod._format_timestamp() == (
            "26 Nov 2026, 11:59:59 PM IST"
        )

    def test_exact_ist_midnight_rolls_the_date(self, monkeypatch):
        """18:30:00 UTC is 12:00:00 AM IST of the NEXT day."""
        _pin_clock(monkeypatch, datetime(2026, 11, 26, 18, 30, 0,
                                         tzinfo=timezone.utc))
        assert logger_mod._format_timestamp() == (
            "27 Nov 2026, 12:00:00 AM IST"
        )

    def test_month_rollover(self, monkeypatch):
        _pin_clock(monkeypatch, datetime(2026, 11, 30, 21, 0, 0,
                                         tzinfo=timezone.utc))
        assert logger_mod._format_timestamp() == (
            "01 Dec 2026, 02:30:00 AM IST"
        )

    def test_year_rollover(self, monkeypatch):
        _pin_clock(monkeypatch, datetime(2026, 12, 31, 19, 0, 0,
                                         tzinfo=timezone.utc))
        assert logger_mod._format_timestamp() == (
            "01 Jan 2027, 12:30:00 AM IST"
        )

    def test_conversion_is_tz_aware_not_manual_arithmetic(self, monkeypatch):
        """The output must EQUAL a plain ``.astimezone(IST)`` of the same
        UTC instant — i.e. the production conversion is the timezone
        machinery itself, with date and time taken from the converted
        datetime (this is what makes +5:30-vs-midnight impossible to
        get wrong)."""
        utc_dt = datetime(2026, 11, 26, 19, 56, 23, tzinfo=timezone.utc)
        _pin_clock(monkeypatch, utc_dt)
        expected_local = utc_dt.astimezone(IST)
        hour12 = expected_local.hour % 12 or 12
        am_pm = "AM" if expected_local.hour < 12 else "PM"
        assert logger_mod._format_timestamp() == (
            f"{expected_local.day:02d} "
            f"{logger_mod._MONTHS[expected_local.month - 1]} "
            f"{expected_local.year:04d}, "
            f"{hour12:02d}:{expected_local.minute:02d}:"
            f"{expected_local.second:02d} {am_pm} IST"
        )
        # And the instant itself is preserved through the conversion.
        assert expected_local.timestamp() == utc_dt.timestamp()

    def test_stored_time_stays_utc(self):
        """The IST display conversion must not touch the stored/scheduled
        side: a UTC datetime converted to IST represents the SAME
        instant (same epoch second)."""
        utc_dt = datetime(2026, 11, 26, 19, 56, 23, tzinfo=timezone.utc)
        local = utc_dt.astimezone(IST)
        assert (local.year, local.month, local.day,
                local.hour, local.minute, local.second) == (
            2026, 11, 27, 1, 26, 23,
        )
        assert local.timestamp() == utc_dt.timestamp()


# ---------------------------------------------------------------------------
# The messages the user actually sees
# ---------------------------------------------------------------------------

class TestUserVisibleMessages:
    async def test_bot_started_message_shows_ist(self, monkeypatch):
        """The startup message carries the IST timestamp (and never a
        UTC one)."""
        _pin_clock(monkeypatch, datetime(2026, 11, 26, 19, 56, 23,
                                         tzinfo=timezone.utc))
        captured: list[str] = []

        async def fake_send_log(text):
            captured.append(text)
            return True

        monkeypatch.setattr(logger_mod, "send_log", fake_send_log)
        app_client = MagicMock()
        app_client.name = "Helper Bot"
        app_client.username = "helper_bot"
        app_client.id = 42
        delivered = await logger_mod.log_bot_started(app_client)
        assert delivered is True
        text = "\n".join(captured)
        assert "BOT STARTED" in text
        assert "27 Nov 2026, 01:26:23 AM IST" in text
        assert "UTC" not in text

    async def test_deletion_log_message_shows_ist(self, monkeypatch):
        """Deletion logs (the logger/activity messages) carry IST too."""
        _pin_clock(monkeypatch, datetime(2026, 11, 26, 19, 56, 23,
                                         tzinfo=timezone.utc))
        record = {
            "chat_id": -1001234567890,
            "message_id": 77,
            "channel_title": "My Channel",
            "reason": "SETDELAY_EXPIRED",
            "source": "AUTODELETE_WORKER",
            "content_text": "hello",
            "media_type": "text",
        }
        text = logger_mod.build_post_deletion_text(
            record, kind="deletion",
        )
        assert "27 Nov 2026, 01:26:23 AM IST" in text
        assert " UTC" not in text
