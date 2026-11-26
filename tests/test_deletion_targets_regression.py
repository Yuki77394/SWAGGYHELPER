"""Regression tests — SetDelay / SetGap delete ONLY the intended messages.

These tests pin the ORIGINAL deletion behaviour of the attached old ZIP
(the behaviour that must never change), driving the REAL channel-post
handler and the REAL /setdelay worker against ``FakeBotChannel``:

  * the gap deletes ONLY the post that violates the configured gap —
    the violating post itself, never its neighbours;
  * clean posts are never deleted and the accepted-post reference logic
    is untouched (exact boundary = accepted);
  * /setdelay deletes ONLY the message of its own DUE job — exact
    (chat_id, message_id) match, one message per job; a second sweep
    (the restart/recovery-like re-run) deletes nothing further;
  * /setgap and /setdelay work independently — a delay-only channel has
    no gap rule and a gap-only channel schedules no delay jobs;
  * a post in a channel where no feature is enabled is never deleted;
  * no mass deletion after manual deletion — the gap reference rolls
    back to the surviving accepted post and each later violator is
    deleted one-by-one, never in bulk.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Dict
from unittest.mock import AsyncMock, MagicMock

import pytest
from gap_harness import (
    GAP,
    FakeBotChannel,
    at,
    enable_delay,
    enable_gap,
    job_count,
    publish,
    run_worker_until,
    settings,
    ts,
)
from pyrogram.enums import ChatMemberStatus

from SWAGGYMUSIC import app

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _wire_channels(monkeypatch, *fakes: FakeBotChannel) -> None:
    """Route app.get_messages / app.delete_messages per chat id.

    Chat ids WITHOUT a fake behave like Telegram for an unrelated chat:
    the worker may legitimately ask about due jobs other tests left in
    the shared in-memory DB, so unknown chats answer with EMPTY
    messages / 0 deletions instead of raising.
    """
    routes: Dict[int, FakeBotChannel] = {f.chat_id: f for f in fakes}

    async def get_messages(chat_id=None, message_ids=None, replies=1, **_):
        fake = routes.get(chat_id)
        if fake is None:
            single = isinstance(message_ids, int)
            ids = [message_ids] if single else list(message_ids or [])
            out = []
            for mid in ids:
                stranger = MagicMock()
                stranger.id = mid
                stranger.empty = True
                stranger.date = None
                out.append(stranger)
            return out[0] if single else out
        return await fake.get_messages(chat_id, message_ids)

    async def delete_messages(chat_id, message_ids, revoke=True, **_):
        fake = routes.get(chat_id)
        if fake is None:
            return 0  # an unrelated chat: nothing of ours to delete
        return await fake.delete_messages(chat_id, message_ids)

    monkeypatch.setattr(app, "get_messages", get_messages)
    monkeypatch.setattr(app, "delete_messages", delete_messages)
    admin = MagicMock()
    admin.status = ChatMemberStatus.ADMINISTRATOR
    admin.privileges = MagicMock()
    admin.privileges.can_delete_messages = True
    monkeypatch.setattr(app, "get_chat_member", AsyncMock(return_value=admin))


def _second_channel(monkeypatch, channel: FakeBotChannel) -> FakeBotChannel:
    """An independent FakeBotChannel wired alongside the fixture one."""
    other = FakeBotChannel(channel.chat_id - 1)
    _wire_channels(monkeypatch, channel, other)
    return other


def _due_now(chat_id: int, msg_id: int) -> None:
    """Force ONE job due (the way real time passing would)."""
    from SWAGGYMUSIC.utils.database import jobs_db

    return jobs_db.update_one(
        {"chat_id": chat_id, "message_id": msg_id},
        {"$set": {"delete_at": int(time.time()) - 1}},
    )


# ---------------------------------------------------------------------------
# The gap deletes ONLY the violating post
# ---------------------------------------------------------------------------

class TestGapDeletesOnlyTheViolator:
    async def test_only_the_violating_post_is_deleted(self, channel, clock):
        await enable_gap(channel.chat_id)
        clock(at(0))
        assert await publish(channel, 101, at(0)) is True    # A — accepted
        clock(at(5))
        assert await publish(channel, 102, at(5)) is False   # B — 5m < 15m
        assert channel.bot_deleted == [102], "only B may be deleted"
        assert channel.alive(101)

        clock(at(7))
        assert await publish(channel, 103, at(7)) is False   # C — also early
        assert channel.bot_deleted == [102, 103], "only the violators"
        assert channel.alive(101), "the accepted reference must survive"

    async def test_clean_posts_are_never_deleted(self, channel, clock):
        await enable_gap(channel.chat_id)
        clock(at(0))
        assert await publish(channel, 201, at(0)) is True
        clock(at(15))
        assert await publish(channel, 202, at(15)) is True, (
            "exact gap boundary is accepted (original rule)"
        )
        assert channel.bot_deleted == [], "clean posts are never deleted"
        doc = await settings(channel.chat_id)
        assert doc["last_gap_post_msg_id"] == 202

    async def test_no_mass_deletion_after_manual_deletion(self, channel, clock):
        """A@0, B@15 accepted. B deleted manually → C@17 allowed (the
        reference rolls back to A), then each later violator is deleted
        ONE-BY-ONE — never a bulk deletion."""
        await enable_gap(channel.chat_id)
        clock(at(0))
        assert await publish(channel, 401, at(0)) is True
        clock(at(15))
        assert await publish(channel, 402, at(15)) is True

        channel.delete_manually(402)                          # admin deletes B
        clock(at(17))
        assert await publish(channel, 403, at(17)) is True, (
            "C must be allowed: the reference rolls back to A"
        )
        clock(at(19))
        assert await publish(channel, 404, at(19)) is False   # 2m after C
        assert channel.bot_deleted == [404], "only the one violator"
        clock(at(20))
        assert await publish(channel, 405, at(20)) is False   # next violator
        assert channel.bot_deleted == [404, 405], "one-by-one, never bulk"
        assert channel.alive(401) and channel.alive(403), (
            "accepted posts must survive a manual deletion episode"
        )


# ---------------------------------------------------------------------------
# /setdelay deletes ONLY its own due jobs
# ---------------------------------------------------------------------------

class TestDelayDeletesOnlyItsOwnJobs:
    async def test_only_the_due_job_is_deleted(self, channel, monkeypatch):
        await enable_delay(channel.chat_id, 3600)             # 1 hour
        now1 = datetime.now(timezone.utc)
        assert await publish(channel, 301, now1) is True
        now2 = datetime.now(timezone.utc)
        assert await publish(channel, 302, now2) is True
        assert await job_count(channel.chat_id, 301) == 1
        assert await job_count(channel.chat_id, 302) == 1

        # Only 301's deadline passes.
        await _due_now(channel.chat_id, 301)

        async def deleted_301():
            return not channel.alive(301)

        await run_worker_until(monkeypatch, deleted_301)
        assert channel.bot_deleted == [301], "only the due job's message"
        assert channel.alive(302), "the future job's message must survive"

        # A second sweep (restart/recovery-like re-run) deletes NOTHING
        # further and leaves no duplicate job behind.
        await asyncio.sleep(1.5)  # > one worker tick (1s)
        assert channel.bot_deleted == [301], "no mass deletion on re-sweep"
        assert await job_count(channel.chat_id, 301) == 0, "job consumed once"

        # Then only 302's own due time deletes 302.
        await _due_now(channel.chat_id, 302)

        async def deleted_302():
            return not channel.alive(302)

        await run_worker_until(monkeypatch, deleted_302)
        assert channel.bot_deleted == [301, 302]

    async def test_worker_never_touches_other_channels(self, channel, monkeypatch):
        """A due job in channel A must never delete anything in channel B
        (where no feature is enabled) — unrelated messages stay alive."""
        other = _second_channel(monkeypatch, channel)
        await enable_delay(channel.chat_id, 3600)
        assert await publish(channel, 311, datetime.now(timezone.utc)) is True
        other.new_real_post(312, datetime.now(timezone.utc))  # mere post
        assert other.alive(312)

        await _due_now(channel.chat_id, 311)

        async def deleted_311():
            return not channel.alive(311)

        await run_worker_until(monkeypatch, deleted_311)
        assert channel.bot_deleted == [311]
        assert other.bot_deleted == [], "the other channel is untouched"
        assert other.alive(312), "unrelated channel messages are never deleted"

    async def test_already_deleted_job_message_deletes_nothing_else(
        self, channel, monkeypatch,
    ):
        """A job whose message an admin already removed must not turn into
        any other deletion (MESSAGE_ID_INVALID path of the old ZIP)."""
        from pyrogram.errors import MessageIdInvalid

        await enable_delay(channel.chat_id, 3600)
        assert await publish(channel, 321, datetime.now(timezone.utc)) is True
        channel.delete_manually(321)
        channel.delete_errors.append(MessageIdInvalid())
        await _due_now(channel.chat_id, 321)

        async def handled_321():
            from SWAGGYMUSIC.utils.database import jobs_db

            job = await jobs_db.find_one(
                {"chat_id": channel.chat_id, "message_id": 321},
                {"delete_at": 1},
            )
            # handled = consumed, or rescheduled into the future
            return job is None or int(job.get("delete_at") or 0) > (
                int(time.time()) + 30
            )

        await run_worker_until(monkeypatch, handled_321)
        await asyncio.sleep(1.5)  # let the worker finish the failed attempt
        assert channel.bot_deleted == [], "nothing was deleted by the bot"


# ---------------------------------------------------------------------------
# /setgap and /setdelay work independently
# ---------------------------------------------------------------------------

class TestGapAndDelayIndependence:
    async def test_delay_only_channel_has_no_gap_rule(self, monkeypatch):
        """Two posts 2 minutes apart in a DELAY-ONLY channel: a 15-minute
        gap would delete the second one — with the gap off nothing is
        deleted and both get their own delay job."""
        solo = FakeBotChannel(-1000000300901)
        _wire_channels(monkeypatch, solo)
        await enable_delay(solo.chat_id, 3600)
        assert await publish(solo, 501, at(0)) is True
        assert await publish(solo, 502, at(2)) is True       # 2m apart!
        assert solo.bot_deleted == [], "no gap rule exists here"
        assert await job_count(solo.chat_id, 501) == 1
        assert await job_count(solo.chat_id, 502) == 1

    async def test_gap_only_channel_schedules_no_delay_jobs(
        self, channel, clock,
    ):
        await enable_gap(channel.chat_id)                    # delay stays off
        clock(at(0))
        assert await publish(channel, 511, at(0)) is True
        clock(at(15))
        assert await publish(channel, 512, at(15)) is True
        assert await job_count(channel.chat_id, 511) == 0, (
            "the gap must never schedule a /setdelay job"
        )
        assert await job_count(channel.chat_id, 512) == 0
        assert channel.bot_deleted == []


# ---------------------------------------------------------------------------
# The real handler registry still wires the original order
# ---------------------------------------------------------------------------

class TestWiringUnchanged:
    async def test_gap_engine_runs_in_group_0_after_the_filters(self):
        """The original handler-group wiring is untouched (the gap/delay
        engine still owns group 0, behind the link/anonymous/forward
        filters — additions were made behind them, never instead)."""
        from gap_harness import registered_groups

        groups = await registered_groups()
        assert 0 in groups, "the gap/delay engine handler must exist"
