"""Private / approval invite-link resolution — explicit checkChatInvite.

The attached old-ZIP behaviour for the wizards' channel-input step is
"accept a numeric Channel ID"; the current repository widens ONLY that
input step (shared resolver, exact ADD CHANNEL prompt) and must handle:

  * ``https://t.me/+HASH``        (private invite)
  * ``https://t.me/joinchat/HASH``(legacy private invite)
  * approval-style invites        (``+`` links with join requests)

with the proper Telegram/Pyrogram API method (``messages.checkChatInvite``,
the same one kurigram's ``get_chat`` uses for invite links) — resolving
the REAL channel id when Telegram allows it (bot already a member) and
reporting the genuine Telegram limitation when it does not (non-member
bots only ever get an id-less preview).  A VALID link must NEVER be
reported as "invalid" because of an ACCESS error — that misreport is
the bug fixed here, so it is pinned as a regression test.

Public @username / public t.me link handling is unchanged (get_chat)
and the numeric-ID path still performs no Telegram call at all.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from pyrogram.errors import (
    ChannelInvalid,
    InviteHashExpired,
    InviteHashInvalid,
)
from pyrogram.raw.functions.messages import CheckChatInvite
from pyrogram.raw.types import (
    Channel as RawChannel,
    Chat as RawChat,
    ChatInvite,
    ChatInviteAlready,
    ChatInvitePeek,
)
from pyrogram import utils as pyro_utils

from SWAGGYMUSIC import app
from SWAGGYMUSIC.utils.channel_resolution import (
    ChannelResolutionError,
    parse_channel_input,
    resolve_channel_input,
)

pytestmark = pytest.mark.asyncio

RAW_CHANNEL_ID = 1234567


def _resolved_id() -> int:
    """The -100… form of the raw channel id (kurigram's own mapping)."""
    return int(pyro_utils.get_channel_id(RAW_CHANNEL_ID))


def _raw_channel(channel_id: int = RAW_CHANNEL_ID) -> RawChannel:
    return RawChannel(
        id=channel_id, title="Secret Channel", photo=None, date=0,
        broadcast=True, megagroup=False,
    )


def _member_answer(channel_id: int = RAW_CHANNEL_ID) -> ChatInviteAlready:
    """Telegram's answer when the bot already used this invite."""
    return ChatInviteAlready(chat=_raw_channel(channel_id))


def _preview_answer(**extra) -> ChatInvite:
    """Telegram's answer for a NON-member bot: metadata without an id."""
    return ChatInvite(
        title="Secret Channel", photo=None, participants_count=10,
        color=0, **extra,
    )


# ---------------------------------------------------------------------------
# Parsing — both private formats are recognised
# ---------------------------------------------------------------------------

class TestInviteParsing:
    def test_plus_hash_link(self):
        assert parse_channel_input("https://t.me/+PrivateInv1te") == (
            "invite", "https://t.me/+PrivateInv1te",
        )

    def test_joinchat_link(self):
        assert parse_channel_input("https://t.me/joinchat/JoinHash12") == (
            "invite", "https://t.me/joinchat/JoinHash12",
        )

    def test_bare_plus_hash_share_sheet_form(self):
        assert parse_channel_input("+PrivateInv1te") == (
            "invite", "https://t.me/+PrivateInv1te",
        )


# ---------------------------------------------------------------------------
# Resolution — the bot IS a member (the user's real scenario)
# ---------------------------------------------------------------------------

class TestMemberResolution:
    async def test_plus_hash_resolves_via_check_chat_invite(self, monkeypatch):
        invoke = AsyncMock(return_value=_member_answer())
        get_chat = AsyncMock(return_value=SimpleChat(_resolved_id(), "Secret"))
        monkeypatch.setattr(app, "invoke", invoke)
        monkeypatch.setattr(app, "get_chat", get_chat)

        chat_id, chat = await resolve_channel_input("https://t.me/+PrivateInv1te")

        assert chat_id == _resolved_id()
        assert chat is not None and chat.title == "Secret"
        # The explicit API method was used with the exact hash:
        invoke.assert_awaited_once()
        asked = invoke.await_args.args[0]
        assert isinstance(asked, CheckChatInvite)
        assert asked.hash == "PrivateInv1te"
        # The rich fetch used the RESOLVED id, not the raw link:
        get_chat.assert_awaited_once_with(_resolved_id())

    async def test_joinchat_form_resolves_the_same_way(self, monkeypatch):
        invoke = AsyncMock(return_value=_member_answer())
        get_chat = AsyncMock(return_value=SimpleChat(_resolved_id(), "Secret"))
        monkeypatch.setattr(app, "invoke", invoke)
        monkeypatch.setattr(app, "get_chat", get_chat)

        chat_id, _ = await resolve_channel_input(
            "https://t.me/joinchat/JoinHash12",
        )
        assert chat_id == _resolved_id()
        assert invoke.await_args.args[0].hash == "JoinHash12"

    async def test_peek_answer_with_chat_resolves(self, monkeypatch):
        invoke = AsyncMock(return_value=ChatInvitePeek(
            chat=_raw_channel(), expires=0,
        ))
        monkeypatch.setattr(app, "invoke", invoke)
        monkeypatch.setattr(app, "get_chat", AsyncMock(side_effect=RuntimeError))

        chat_id, chat = await resolve_channel_input("https://t.me/+PeekInv1te")
        assert chat_id == _resolved_id()
        assert chat is None  # the rich fetch failed — the id is still good

    async def test_rich_fetch_failure_still_returns_the_id(self, monkeypatch):
        invoke = AsyncMock(return_value=_member_answer())
        monkeypatch.setattr(app, "invoke", invoke)
        monkeypatch.setattr(app, "get_chat", AsyncMock(side_effect=RuntimeError))

        chat_id, chat = await resolve_channel_input("https://t.me/+MemberInv1")
        assert chat_id == _resolved_id()
        assert chat is None

    async def test_basic_group_member_answer_maps_to_negative_id(
        self, monkeypatch,
    ):
        answer = ChatInviteAlready(chat=RawChat(
            id=777, title="Old Group", photo=None, date=0,
            participants_count=3, version=1,
        ))
        monkeypatch.setattr(app, "invoke", AsyncMock(return_value=answer))
        monkeypatch.setattr(app, "get_chat", AsyncMock(side_effect=RuntimeError))

        chat_id, _ = await resolve_channel_input("https://t.me/+GroupInv1te")
        assert chat_id == -777


# ---------------------------------------------------------------------------
# Resolution — the bot is NOT a member (the honest Telegram limitation)
# ---------------------------------------------------------------------------

class TestNonMemberLimitation:
    async def test_preview_without_id_is_reported_honestly(self, monkeypatch):
        invoke = AsyncMock(return_value=_preview_answer())
        monkeypatch.setattr(app, "invoke", invoke)

        with pytest.raises(ChannelResolutionError) as exc:
            await resolve_channel_input("https://t.me/+NotMember1")
        assert exc.value.code == "invite_unresolvable"
        assert "can't resolve this private invite" in exc.value.user_message
        assert "add me to the channel" in exc.value.user_message.lower()
        # Telegram WAS asked (nothing was guessed or faked):
        invoke.assert_awaited_once()

    async def test_approval_invite_same_honest_limitation(self, monkeypatch):
        invoke = AsyncMock(return_value=_preview_answer(request_needed=True))
        monkeypatch.setattr(app, "invoke", invoke)

        with pytest.raises(ChannelResolutionError) as exc:
            await resolve_channel_input("https://t.me/+ApprovalInv1")
        assert exc.value.code == "invite_unresolvable"


# ---------------------------------------------------------------------------
# Error mapping — a valid link is never called "invalid"
# ---------------------------------------------------------------------------

class TestHonestErrorMapping:
    async def test_expired_invite(self, monkeypatch):
        monkeypatch.setattr(
            app, "invoke", AsyncMock(side_effect=InviteHashExpired()),
        )
        with pytest.raises(ChannelResolutionError) as exc:
            await resolve_channel_input("https://t.me/+OldInv1te")
        assert exc.value.code == "invite_expired"
        assert "expired" in exc.value.user_message.lower()

    async def test_invalid_hash_invite(self, monkeypatch):
        monkeypatch.setattr(
            app, "invoke", AsyncMock(side_effect=InviteHashInvalid()),
        )
        with pytest.raises(ChannelResolutionError) as exc:
            await resolve_channel_input("https://t.me/+BadInv1te")
        assert exc.value.code == "invite_invalid"

    async def test_access_error_on_valid_link_is_NOT_invalid_link(
        self, monkeypatch,
    ):
        """REGRESSION for the reported bug: ChannelInvalid (an ACCESS
        failure after a successful invite check) must not be reported
        as "this invite link is invalid"."""
        monkeypatch.setattr(
            app, "invoke", AsyncMock(side_effect=ChannelInvalid()),
        )
        with pytest.raises(ChannelResolutionError) as exc:
            await resolve_channel_input("https://t.me/+ValidBut1")
        assert exc.value.code == "unreachable"
        assert "invite link is invalid" not in exc.value.user_message.lower()
        assert "can't reach that channel" in exc.value.user_message.lower()

    async def test_raw_layer_unusable_falls_back_to_get_chat(self, monkeypatch):
        """A client whose raw layer is unusable (stubs, older forks):
        kurigram's own get_chat invite path is used instead — same
        honest outcomes."""
        monkeypatch.setattr(
            app, "invoke", AsyncMock(side_effect=ConnectionError("no session")),
        )
        get_chat = AsyncMock(return_value=SimpleChat(_resolved_id(), "Secret"))
        monkeypatch.setattr(app, "get_chat", get_chat)

        chat_id, chat = await resolve_channel_input("https://t.me/+PrivateInv1te")
        assert chat_id == _resolved_id()
        get_chat.assert_awaited_once_with("https://t.me/+PrivateInv1te")


# ---------------------------------------------------------------------------
# The unchanged paths
# ---------------------------------------------------------------------------

class SimpleChat:
    def __init__(self, chat_id: int, title: str):
        self.id = chat_id
        self.title = title


class TestUnchangedPaths:
    async def test_numeric_id_needs_no_telegram_call(self, monkeypatch):
        invoke = AsyncMock()
        get_chat = AsyncMock()
        monkeypatch.setattr(app, "invoke", invoke)
        monkeypatch.setattr(app, "get_chat", get_chat)

        chat_id, chat = await resolve_channel_input(-1001234567890)
        assert chat_id == -1001234567890
        assert chat is None
        invoke.assert_not_awaited()
        get_chat.assert_not_awaited()

    async def test_public_username_never_uses_check_chat_invite(self, monkeypatch):
        invoke = AsyncMock()
        get_chat = AsyncMock(return_value=SimpleChat(-1001234567890, "Public"))
        monkeypatch.setattr(app, "invoke", invoke)
        monkeypatch.setattr(app, "get_chat", get_chat)

        chat_id, chat = await resolve_channel_input("@publicchannel")
        assert chat_id == -1001234567890
        assert chat.title == "Public"
        get_chat.assert_awaited_once_with("@publicchannel")
        invoke.assert_not_awaited(), "public inputs stay on get_chat"

    async def test_public_tme_link_resolves_to_channel_id(self, monkeypatch):
        monkeypatch.setattr(
            app, "invoke", AsyncMock(),
        )
        monkeypatch.setattr(
            app, "get_chat",
            AsyncMock(return_value=SimpleChat(-1001234567890, "Public")),
        )
        chat_id, _ = await resolve_channel_input("https://t.me/publicchannel")
        assert chat_id == -1001234567890
