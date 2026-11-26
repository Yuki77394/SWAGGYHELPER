"""Shared channel-input resolution — ONE mechanism for every feature.

=====================================================================
 WHY THIS MODULE EXISTS
=====================================================================

Every channel-specific feature (/setgap, /setdelay, /setlink,
/setforward, /setanonymous, /bannedwords, /approvalmode, /createpost,
/Schedule …) used to ask for a raw numeric Channel ID and parse it
with ``int(raw)``.  Users, however, naturally send the channel's
@username, a t.me link, or a private invite link — and every one of
those is a valid way to name a channel on Telegram.

This module is the SINGLE parser/resolver all of those wizards share:

  * ``parse_channel_input``      — pure, no I/O: recognise the input
    form (numeric ID / @username / bare username / public t.me link /
    private or approval invite link) and normalise it;
  * ``resolve_channel_input``    — turn that into a real channel id via
    the Telegram API (only when needed) and return ``(chat_id, chat)``;
  * ``CHANNEL_INPUT_PROMPT``     — the exact UI text every wizard shows
    when it asks for a channel;
  * ``ChannelResolutionError``   — one failure type carrying a clear,
    user-facing HTML message (``.user_message``) and a machine code
    (``.code``) for logging.

=====================================================================
 WHAT EACH INPUT FORM BECOMES
=====================================================================

  * ``-1001234567890``                → kind ``id``       (int; NO API
    call here — the feature's own ``verify_channel_admin`` /
    ``_check_channel`` already checks bot access + permissions and
    keeps its existing behaviour and messages)
  * ``@channelname`` / ``channelname``→ kind ``username`` →
    ``app.get_chat("@channelname")`` (Telegram resolves public
    usernames; a private/inexistent one raises and is mapped to a
    clear error)
  * ``https://t.me/channelname``      → kind ``username`` (public link)
  * ``https://t.me/+invitecode``      → kind ``invite``  → resolved
    EXPLICITLY with ``messages.checkChatInvite`` (the same method
    kurigram's ``get_chat`` uses for invite links):
      - the bot is ALREADY a member  → ``ChatInviteAlready`` → the real
        channel id is returned and the workflow continues;
      - the bot is NOT a member      → Telegram answers with invite
        metadata only (a *preview* with NO id) — Telegram does
        not reveal the channel behind an invite link to non-members,
        and a bot cannot join a private channel by itself.  That is an
        API limitation, reported honestly: the user is told to add the
        bot as an admin first and then send the @username, link or ID.
  * ``https://t.me/joinchat/…``       → legacy private invite (same
    handling)
  * approval invites (``+`` links of channels with join requests) are
    the same object on the API — resolvable exactly when the bot is
    already a member; never claimed otherwise.

Invalid / expired / inaccessible inputs each get their own message
(``INVITE_HASH_INVALID`` / ``INVITE_HASH_EXPIRED`` / ``ChannelPrivate``
/ ``PeerIdInvalid`` / preview-without-id …), so the user always knows
what went wrong and what to do next.  Access errors on a VALID invite
(``ChannelInvalid`` & friends) are reported as access problems — never
as "this invite link is invalid".

Feature-specific logic (settings, verification, menus, logging) is
NOT touched: a feature calls ``resolve_channel_input`` in place of its
old ``int(raw)`` line and otherwise continues its original workflow.
"""

import re
from typing import Any, Optional, Tuple

from SWAGGYMUSIC.logging import LOGGER

log = LOGGER(__name__)


# ---------------------------------------------------------------------------
# The prompt shown wherever a channel is requested (exact UI text)
# ---------------------------------------------------------------------------

CHANNEL_INPUT_PROMPT = (
    "➕ ᴀᴅᴅ ᴄʜᴀɴɴᴇʟ\n\n"
    "sᴇɴᴅ ᴛʜᴇ ᴄʜᴀɴɴᴇʟ — ɪᴛs @username, ᴀ ᴛ.ᴍᴇ ʟɪɴᴋ, ᴏʀ ɪᴛs ɪᴅ "
    "(ʟɪᴋᴇ -1001234567890).\n\n"
    "ᴘᴜʙʟɪᴄ, ᴘʀɪᴠᴀᴛᴇ ᴀɴᴅ ᴀᴘᴘʀᴏᴠᴀʟ ɪɴᴠɪᴛᴇ ʟɪɴᴋꜱ ᴀʀᴇ ꜱᴜᴘᴘᴏʀᴛᴇᴅ.\n\n"
    "ᴍᴀᴋᴇ ꜱᴜʀᴇ ᴛʜᴇ ʙᴏᴛ ɪꜱ ᴀɴ ᴀᴅᴍɪɴ ɪɴ ᴛʜᴇ ᴄʜᴀɴɴᴇʟ.\n\n"
    "sᴇɴᴅ /cancel ᴛᴏ ᴄᴀɴᴄᴇʟ."
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class ChannelResolutionError(Exception):
    """A channel input could not be parsed or resolved.

    ``user_message`` is a ready-to-send HTML string for the user;
    ``code`` is a stable machine identifier ("invalid_input",
    "unreachable", "invite_unresolvable", "invite_expired",
    "invite_invalid") for logging and tests.  Never carries secrets.
    """

    def __init__(self, user_message: str, *, code: str = "invalid_input",
                 cause: Optional[BaseException] = None) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.code = code
        self.cause = cause


_INVALID_INPUT_TEXT = (
    "❌ <b>I couldn't recognise that as a channel.</b>\n\n"
    "Send the channel's <b>@username</b>, a <b>t.me link</b> "
    "(public or private invite), or its numeric <b>ID</b> — "
    "for example <code>-1001234567890</code>."
)

_UNREACHABLE_TEXT = (
    "❌ <b>I can't reach that channel.</b>\n\n"
    "Make sure I'm added there as an <b>admin</b>. If the channel is "
    "private, add me first, then send its @username, t.me link or ID.\n\n"
    "<code>{detail}</code>"
)

_INVITE_UNRESOLVABLE_TEXT = (
    "❌ <b>I can't resolve this private invite link.</b>\n\n"
    "Telegram only reveals which channel a private invite link belongs "
    "to <b>after I've been added to that channel</b> — bots cannot join "
    "a private channel by themselves.\n\n"
    "Add me to the channel as an <b>admin</b> first, then send its "
    "<b>@username</b>, its <b>t.me link</b> or its numeric <b>ID</b>."
)

_INVITE_EXPIRED_TEXT = (
    "❌ <b>This invite link has expired or was revoked.</b>\n\n"
    "Ask the channel owner for a fresh link, or send the channel's "
    "<b>@username</b> or numeric <b>ID</b>."
)

_INVITE_INVALID_TEXT = (
    "❌ <b>This invite link is invalid.</b>\n\n"
    "Check the link and send it again, or use the channel's "
    "<b>@username</b> or numeric <b>ID</b>."
)

_USERNAME_INVALID_TEXT = (
    "❌ <b>That username doesn't look valid.</b>\n\n"
    "Telegram usernames use 4-64 letters, digits or underscores — "
    "for example <code>@my_channel</code>."
)


# ---------------------------------------------------------------------------
# Pure parsing (no Telegram I/O)
# ---------------------------------------------------------------------------

# A Telegram channel/user id: an ASCII integer, optional minus, ≤15 digits.
# (int() alone would also accept "1_000", "+5", "٣٣٣" and other spellings
# that are NOT Telegram ids — mirroring utils/user_resolution.py's strict
# parse.)
_ID_RE = re.compile(r"^-?[0-9]{1,15}$")

# A Telegram username handle: 4-64 letters/digits/underscores.
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{4,64}$")

# An invite-link hash: letters, digits, "-" and "_" (Telegram's own
# INVITE_LINK_RE accepts exactly ``[\w-]+``).
_INVITE_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")

# t.me / telegram.me (also t.org / t.dog) links.
_TME_LINK_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t(?:elegram)?\.(?:me|org|dog))/(\S+)$",
    re.IGNORECASE,
)

# Parsed input: ("id", int) | ("username", "@name") | ("invite", link).
_Parsed = Tuple[str, Any]


def _invalid(code: str = "invalid_input") -> ChannelResolutionError:
    return ChannelResolutionError(_INVALID_INPUT_TEXT, code=code)


def parse_channel_input(raw: Any) -> _Parsed:
    """Classify raw user input WITHOUT any Telegram call.  Raises
    :class:`ChannelResolutionError` (code ``invalid_input``) when the
    text cannot name a channel at all.

    Accepted forms — the ones named in ``CHANNEL_INPUT_PROMPT``:

    * numeric id:            ``-1001234567890`` (also plain ``-123…``)
    * @username:             ``@channelname``
    * bare username:         ``channelname`` (treated as @username)
    * public link:           ``https://t.me/channelname`` (scheme and
      ``www.`` optional; ``telegram.me``, ``t.me/s/name`` previews too)
    * private invite:        ``https://t.me/+hash`` or the legacy
      ``https://t.me/joinchat/hash`` (scheme optional, ``+hash`` alone
      accepted) — private AND approval-invite links share this form
    """
    text = str(raw or "").strip()
    if not text:
        raise _invalid()

    # Numeric Channel ID — no API call needed to know it.
    if _ID_RE.match(text):
        return "id", int(text)

    # @username
    if text.startswith("@"):
        handle = text[1:]
        if not _USERNAME_RE.match(handle):
            raise ChannelResolutionError(
                _USERNAME_INVALID_TEXT, code="invalid_input",
            )
        return "username", "@" + handle

    # t.me links (public + private invite + approval invite)
    link_match = _TME_LINK_RE.match(text)
    if link_match:
        # Cut any query string / fragment before inspecting the path.
        path = re.split(r"[?#]", link_match.group(1), maxsplit=1)[0]
        path = path.rstrip("/")
        lowered = path.lower()
        if lowered.startswith("+"):
            invite_hash = path[1:]
            if not _INVITE_HASH_RE.match(invite_hash):
                raise _invalid()
            return "invite", f"https://t.me/{path}"
        if lowered.startswith("joinchat/"):
            invite_hash = path[len("joinchat/"):]
            if not _INVITE_HASH_RE.match(invite_hash) or not invite_hash:
                raise _invalid()
            return "invite", f"https://t.me/joinchat/{invite_hash}"
        # t.me/s/<name> is the web preview of a public channel.
        if lowered.startswith("s/"):
            path = path[2:]
        if "/" in path or not _USERNAME_RE.match(path):
            raise _invalid()
        return "username", "@" + path

    # A bare "+hash" — the share-sheet form of an invite link.
    if text.startswith("+"):
        invite_hash = text[1:]
        if not _INVITE_HASH_RE.match(invite_hash):
            raise _invalid()
        return "invite", f"https://t.me/{text}"

    # A bare word — most likely the username typed without the @.
    if _USERNAME_RE.match(text):
        return "username", "@" + text

    raise _invalid()


# ---------------------------------------------------------------------------
# Resolution (Telegram I/O only where an id cannot be known locally)
# ---------------------------------------------------------------------------

def _unreachable(exc: Exception) -> ChannelResolutionError:
    return ChannelResolutionError(
        _UNREACHABLE_TEXT.format(detail=type(exc).__name__),
        code="unreachable",
        cause=exc,
    )


def _invite_api_failure(exc: Exception) -> ChannelResolutionError:
    """Map a Telegram failure DURING invite resolution to an honest error.

    Only the invite-hash errors mean the LINK itself is bad:

    * ``InviteHashExpired`` (Telegram ``INVITE_HASH_EXPIRED``) — the link
      was revoked or has expired;
    * ``InviteHashInvalid`` (``INVITE_HASH_INVALID``) — the link is
      malformed or points nowhere.

    Every OTHER error — ``ChannelInvalid``, ``PeerIdInvalid``,
    ``ChatAdminRequired``, network problems, … — is an ACCESS failure on
    a possibly perfectly valid link, so it must NOT be reported as
    "this invite link is invalid" (that misreport was exactly the bug
    this resolver used to have).  Such failures get the "I can't reach
    that channel" message with the real Telegram error name shown.
    """
    name = type(exc).__name__.upper()
    if "EXPIRED" in name:
        return ChannelResolutionError(
            _INVITE_EXPIRED_TEXT, code="invite_expired", cause=exc,
        )
    if "INVALID" in name and ("INVITE" in name or "HASH" in name):
        return ChannelResolutionError(
            _INVITE_INVALID_TEXT, code="invite_invalid", cause=exc,
        )
    return _unreachable(exc)


def _is_rpc_error(exc: BaseException) -> bool:
    """True for a genuine Telegram API error (not a local/transport one).

    Kurigram's base class is ``pyrogram.errors.RPCError`` (older forks
    named it ``PyrogramError``) — both are accepted so the resolver
    stays correct across versions.
    """
    try:
        from pyrogram.errors import RPCError as _rpc_base
    except Exception:
        try:
            from pyrogram.errors import PyrogramError as _rpc_base
        except Exception:
            return False
    return isinstance(exc, _rpc_base)


# ---------------------------------------------------------------------------
# Private / approval invite links — explicit messages.checkChatInvite
# ---------------------------------------------------------------------------

# The normalized invite forms parse_channel_input produces:
#   https://t.me/+HASH           https://t.me/joinchat/HASH
_INVITE_HASH_EXTRACT_RE = re.compile(
    r"^https://t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)$"
)


def _invite_hash(link: str) -> Optional[str]:
    match = _INVITE_HASH_EXTRACT_RE.match(str(link or ""))
    return match.group(1) if match else None


def _raw_chat_id(chat: Any) -> Optional[int]:
    """A raw MTProto chat object's real id (the -100… channel form).

    ``raw.types.Channel`` → ``utils.get_channel_id`` (what kurigram's own
    ``get_chat`` does for invite answers); ``raw.types.Chat`` (a basic
    group) → the negative ``-id`` form.  Anything else has no usable id.
    """
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        return None
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return None
    type_name = type(chat).__name__
    if type_name.endswith("Channel"):
        try:
            from pyrogram import utils as pyro_utils

            return int(pyro_utils.get_channel_id(chat_id))
        except Exception:
            return int(f"-100{chat_id}")
    if type_name == "Chat":  # raw.types.Chat — a basic group
        return -chat_id
    return None


async def _resolve_invite(app_client: Any, link: str) -> Tuple[int, Any]:
    """Resolve a private/approval invite link to its real channel id.

    The proper API method (supported by kurigram 2.2.25 and used by its
    own ``get_chat`` for invite links) is ``messages.checkChatInvite`` —
    called here EXPLICITLY so every possible answer is handled honestly:

    * ``ChatInviteAlready`` — the bot already used this invite, i.e. it
      IS a member: the real chat comes back and the real channel id is
      returned (the workflow continues exactly as with a numeric id).
    * ``ChatInvitePeek`` — same id extraction when Telegram includes the
      chat (public-adjacent previews).
    * ``ChatInvite`` — invite METADATA only, with NO id: the bot is NOT
      a member.  Telegram does not reveal which channel sits behind an
      invite link to non-members and a bot cannot join a private channel
      by itself — reported honestly, never guessed (admin status of the
      USER does not make the link decodable for the BOT either).
    * ``InviteHashExpired`` / ``InviteHashInvalid`` — accurate "expired"
      / "invalid" errors for a genuinely bad link.

    Any other Telegram error (``ChannelInvalid``, ``PeerIdInvalid``, …)
    is an ACCESS failure, not a bad link, and is reported as such.
    """
    from pyrogram.raw import functions as raw_functions
    from pyrogram.raw import types as raw_types

    invite_hash = _invite_hash(link)
    if not invite_hash:
        raise _invalid()

    answer = await app_client.invoke(
        raw_functions.messages.CheckChatInvite(hash=invite_hash),
    )

    chat = getattr(answer, "chat", None)
    if chat is not None:  # ChatInviteAlready / ChatInvitePeek
        chat_id = _raw_chat_id(chat)
        if chat_id is None:
            raise ChannelResolutionError(
                _INVITE_UNRESOLVABLE_TEXT, code="invite_unresolvable",
            )
        # Best-effort rich Chat (title, username, …).  The features only
        # need the id, so a failed fetch never fails the resolution.
        rich = None
        try:
            rich = await app_client.get_chat(chat_id)
        except Exception:
            rich = None
        return int(chat_id), rich

    if isinstance(answer, raw_types.ChatInvite):
        # Id-less preview — the bot is NOT a member of that channel.
        raise ChannelResolutionError(
            _INVITE_UNRESOLVABLE_TEXT, code="invite_unresolvable",
        )

    # Unknown answer shape with no chat inside — cannot be resolved.
    raise ChannelResolutionError(
        _INVITE_UNRESOLVABLE_TEXT, code="invite_unresolvable",
    )


def _chat_result(chat: Any, *, kind: str = "username") -> Tuple[int, Any]:
    """Normalise a kurigram ``Chat`` from ``get_chat`` to ``(id, chat)``.

    ``id``-less chats are kurigram's id-less PREVIEW for a non-member
    invite (Telegram hides the channel behind an invite from a bot that
    is not a member) — reported honestly for invite inputs.  For a
    public username an id-less answer is an ACCESS problem, not a bad
    link.  A non-integer id is treated as unreachable rather than
    leaking a raw string into feature workflows.
    """
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        if kind == "invite":
            raise ChannelResolutionError(
                _INVITE_UNRESOLVABLE_TEXT, code="invite_unresolvable",
            )
        raise ChannelResolutionError(
            _UNREACHABLE_TEXT.format(detail="chat id not resolvable"),
            code="unreachable",
        )
    try:
        return int(chat_id), chat
    except (TypeError, ValueError):
        raise ChannelResolutionError(
            _UNREACHABLE_TEXT.format(detail="chat id not resolvable"),
            code="unreachable",
        )


async def resolve_channel_input(
    raw: Any,
    *,
    app_client: Any = None,
) -> Tuple[int, Any]:
    """Parse the user's input and resolve it to a real channel id.

    Returns ``(chat_id, chat)``.  ``chat`` is the Telegram Chat object
    when one was fetched during resolution (``None`` for a pure numeric
    id, where the feature's own verification fetches it as before).

    Raises :class:`ChannelResolutionError` with a clear, user-facing
    ``.user_message`` when the input cannot be understood, is
    unreachable, or is a private/approval invite Telegram refuses to
    resolve for a non-member bot.  NEVER claims that every private
    invite can be resolved — the API limitation is stated as-is.

    Access + admin-permission checks stay with each feature's existing
    ``verify_channel_admin`` (unchanged messages and behaviour).
    """
    kind, value = parse_channel_input(raw)  # may raise invalid_input

    if kind == "id":
        # Nothing to resolve: the numeric id IS the channel id.  Access
        # and permission checks belong to the feature's own verifier.
        return int(value), None

    if app_client is None:
        from SWAGGYMUSIC import app as app_client  # default client

    if kind == "invite":
        try:
            return await _resolve_invite(app_client, value)
        except ChannelResolutionError:
            raise
        except Exception as exc:
            if _is_rpc_error(exc):
                # Telegram answered with an error: expired / invalid hash
                # vs. everything else (an ACCESS failure, not a bad link).
                raise _invite_api_failure(exc)
            # The raw layer was unusable (a stubbed/custom client, a fork
            # without it) — kurigram's own get_chat understands invite
            # links too; its errors follow the SAME honest mapping.
            try:
                chat = await app_client.get_chat(value)
            except Exception as exc2:
                raise _invite_api_failure(exc2)
            return _chat_result(chat, kind="invite")

    # Public @username / public t.me link — get_chat, as before.
    try:
        chat = await app_client.get_chat(value)
    except Exception as exc:
        raise _unreachable(exc)

    return _chat_result(chat, kind="username")


__all__ = [
    "CHANNEL_INPUT_PROMPT",
    "ChannelResolutionError",
    "parse_channel_input",
    "resolve_channel_input",
]
