"""Deletion audit archiver.

A deleted channel post is forwarded (not copied/re-uploaded) to the dedicated
audit channel. A separate detail message is sent to LOGGER_ID with a clickable
link to that forwarded post. MongoDB retains the audit record without a TTL.

Forward/log delivery is best-effort and must never prevent the original
moderation deletion. Ambiguous Telegram-send outcomes are marked "uncertain"
rather than blindly retried, avoiding duplicate forwards/logs after a crash.
"""
import html
from datetime import datetime, timezone

import config
from pyrogram.errors import FloodWait, RPCError

from SWAGGYMUSIC.logging import LOGGER
from SWAGGYMUSIC.utils.database import audit_db

log = LOGGER("SWAGGYMUSIC.deletion_audit")


def _event_key(chat_id: int, message_id: int) -> str:
    return f"{int(chat_id)}:{int(message_id)}"


def _message_link(chat, chat_id: int, message_id: int) -> str:
    username = getattr(chat, "username", None) if chat is not None else None
    if username:
        return f"https://t.me/{username}/{int(message_id)}"
    raw = str(int(chat_id))
    internal = raw[4:] if raw.startswith("-100") else raw.lstrip("-")
    return f"https://t.me/c/{internal}/{int(message_id)}"


def _actor_details(message) -> dict:
    """Capture Telegram-exposed sender data without inventing admin identity."""
    sender = getattr(message, "from_user", None)
    sender_chat = getattr(message, "sender_chat", None)
    return {
        "sender_user_id": getattr(sender, "id", None),
        "sender_user_name": getattr(sender, "first_name", None),
        "sender_username": getattr(sender, "username", None),
        "sender_chat_id": getattr(sender_chat, "id", None),
        "sender_chat_title": getattr(sender_chat, "title", None),
        "author_signature": getattr(message, "author_signature", None),
        "verified_admin_id": None,
        "identity_note": (
            "Telegram does not expose the responsible admin ID for this channel post."
        ),
    }


def _format_log(record: dict, audit_link: str, original_link: str) -> str:
    author = record.get("author") or {}
    signature = author.get("author_signature") or "Not provided by Telegram"
    sender_name = (
        author.get("sender_user_name")
        or author.get("sender_chat_title")
        or signature
        or "Unknown"
    )
    sender_user_id = author.get("sender_user_id")
    sender_chat_id = author.get("sender_chat_id")
    identity = (
        f"Telegram user ID: {sender_user_id}"
        if sender_user_id
        else f"Sender chat ID: {sender_chat_id}"
        if sender_chat_id
        else "Unknown"
    )
    verified_admin_id = author.get("verified_admin_id") or "Not exposed by Telegram"
    created_at = record.get("created_at") or datetime.now(timezone.utc)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return (
        "<b>🧾 DELETION AUDIT</b>\n\n"
        f"<b>Channel ID:</b> <code>{int(record['chat_id'])}</code>\n"
        f"<b>Original Post ID:</b> <code>{int(record['message_id'])}</code>\n"
        f"<b>Author / sender:</b> {html.escape(str(sender_name))}\n"
        f"<b>Sender identity:</b> <code>{html.escape(str(identity))}</code>\n"
        f"<b>Verified admin ID:</b> <code>{html.escape(str(verified_admin_id))}</code>\n"
        f"<b>Author signature:</b> {html.escape(str(signature))}\n"
        f"<b>Deletion reason:</b> <code>{html.escape(str(record.get('reason', 'UNKNOWN')))}</code>\n"
        f"<b>Deletion source:</b> <code>{html.escape(str(record.get('source', 'UNKNOWN')))}</code>\n"
        f"<b>Deletion executor:</b> <code>SWAGGYHELPER (bot)</code>\n"
        f"<b>Deletion status:</b> <code>{html.escape(str(record.get('deletion_status', 'PENDING')))}</code>\n"
        f"<b>Audit captured (UTC):</b> <code>{created_at.strftime('%Y-%m-%d %H:%M:%S')}</code>\n"
        + (
            f"<b>Deleted at (UTC):</b> <code>{record['deleted_at'].strftime('%Y-%m-%d %H:%M:%S')}</code>\n"
            if record.get("deleted_at") else ""
        )
        + "\n"
        f'<a href="{html.escape(audit_link, quote=True)}">📎 View forwarded post in Audit Channel</a>\n'
        f'<a href="{html.escape(original_link, quote=True)}">🔗 Original post link</a>'
    )


async def _send_failure_alert(app, record: dict, detail: str) -> None:
    """Send at most one failure alert; don't let alert errors escape."""
    if not config.LOGGER_ID or app is None:
        return
    event_key = record["event_key"]
    try:
        current = await audit_db.find_one({"event_key": event_key}) or {}
        if current.get("failure_log_message_id") or current.get("failure_alert_status") in {
            "attempting", "uncertain"
        }:
            return
        claim = await audit_db.update_one(
            {"event_key": event_key, "failure_alert_status": {"$nin": ["attempting", "sent", "uncertain"]}},
            {"$set": {"failure_alert_status": "attempting"}},
        )
        if not claim.modified_count:
            return
        alert = (
            "<b>⚠️ DELETION AUDIT NEEDS ATTENTION</b>\n\n"
            f"<b>Channel:</b> <code>{int(record['chat_id'])}</code>\n"
            f"<b>Post ID:</b> <code>{int(record['message_id'])}</code>\n"
            f"<b>Original reason:</b> <code>{html.escape(str(record.get('reason', 'UNKNOWN')))}</code>\n"
            f"<b>Archive state:</b> <code>{html.escape(str(detail))}</code>\n"
            "The original deletion flow will continue. Check this event in MongoDB."
        )
        sent = await app.send_message(
            chat_id=config.LOGGER_ID,
            text=alert,
            disable_web_page_preview=True,
        )
        await audit_db.update_one(
            {"event_key": event_key},
            {"$set": {
                "failure_log_message_id": int(sent.id),
                "logs_chat_id": int(config.LOGGER_ID),
                "failure_alert_status": "sent",
                "updated_at": datetime.now(timezone.utc),
            }},
        )
    except Exception as exc:
        log.warning("Could not send audit failure alert for %s: %s", event_key, type(exc).__name__)
        try:
            await audit_db.update_one(
                {"event_key": event_key},
                {"$set": {"failure_alert_status": "uncertain",
                           "updated_at": datetime.now(timezone.utc)}},
            )
        except Exception:
            pass


async def mark_deletion_result(
    chat_id: int,
    message_id: int,
    *,
    status: str,
    detail: str = "",
) -> None:
    """Persist the actual delete outcome and refresh the existing detail log.

    Called only after the Telegram delete operation returns. This keeps the
    log honest: an archived/forwarded post is not labelled deleted merely
    because the bot attempted to delete it.
    """
    event_key = _event_key(chat_id, message_id)
    now = datetime.now(timezone.utc)
    try:
        await audit_db.update_one(
            {"event_key": event_key},
            {"$set": {
                "deletion_status": str(status).upper(),
                "deletion_result_detail": str(detail)[:300],
                "deleted_at": now if str(status).lower() == "deleted" else None,
                "updated_at": now,
            }},
        )
        record = await audit_db.find_one({"event_key": event_key}) or {}
        log_message_id = record.get("log_message_id")
        audit_message_id = record.get("audit_message_id")
        if not log_message_id or not config.LOGGER_ID or not audit_message_id:
            return
        from SWAGGYMUSIC import app
        audit_chat = await app.get_chat(config.AUDIT_CHANNEL_ID)
        audit_link = _message_link(audit_chat, config.AUDIT_CHANNEL_ID, audit_message_id)
        original_link = record.get("original_link") or _message_link(
            None, chat_id, message_id
        )
        await app.edit_message_text(
            chat_id=config.LOGGER_ID,
            message_id=int(log_message_id),
            text=_format_log(record, audit_link, original_link),
            disable_web_page_preview=True,
        )
    except Exception as exc:
        # Audit maintenance must never interfere with the existing deletion flow.
        log.warning(
            "Could not update deletion outcome in audit log chat=%s message=%s: %s",
            chat_id, message_id, type(exc).__name__,
        )


async def archive_deletion(
    chat_id: int,
    message_id: int,
    *,
    reason: str,
    source: str,
    message=None,
) -> dict:
    """Persist, forward, and log a deletion event.

    The first observed reason/source are immutable. Retry details are stored
    separately, so e.g. SETDELAY_EXPIRED is not overwritten by a later
    SETDELAY_RETRY. Forward/log send attempts are claimed atomically. If the
    process crashes after Telegram accepts a send but before MongoDB stores
    its returned message ID, the state becomes uncertain and is not blindly
    resent (which avoids duplicate archive messages).
    """
    event_key = _event_key(chat_id, message_id)
    now = datetime.now(timezone.utc)
    result = {
        "event_key": event_key,
        "forwarded": False,
        "logged": False,
        "audit_link": None,
        "status": "disabled",
    }
    if not config.AUDIT_CHANNEL_ID:
        return result

    app = None
    record = {
        "event_key": event_key,
        "chat_id": int(chat_id),
        "message_id": int(message_id),
        "reason": str(reason),
        "source": str(source),
    }
    try:
        from SWAGGYMUSIC import app

        # Keep the first/original reason and source immutable.
        await audit_db.update_one(
            {"event_key": event_key},
            {
                "$setOnInsert": {
                    **record,
                    "created_at": now,
                    "reason": str(reason),
                    "source": str(source),
                    "forward_status": "pending",
                    "log_status": "pending",
                    "archive_status": "pending",
                    "deletion_status": "PENDING",
                },
                "$set": {
                    "last_attempt_reason": str(reason),
                    "last_attempt_source": str(source),
                    "last_attempt_at": now,
                    "updated_at": now,
                },
                "$inc": {"attempt_count": 1},
            },
            upsert=True,
        )
        current = await audit_db.find_one({"event_key": event_key}) or {}
        if message is None:
            message = await app.get_messages(int(chat_id), int(message_id))
        if not message or getattr(message, "empty", False):
            await audit_db.update_one(
                {"event_key": event_key},
                {"$set": {"archive_status": "source_message_unavailable",
                           "updated_at": datetime.now(timezone.utc)}},
            )
            result["status"] = "source_message_unavailable"
            await _send_failure_alert(app, current, result["status"])
            return result

        chat = getattr(message, "chat", None)
        text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
        author = _actor_details(message)
        await audit_db.update_one(
            {"event_key": event_key},
            {"$set": {
                "author": author,
                "content_text": text,
                "media_type": str(getattr(getattr(message, "media", None), "name", "text") or "text"),
                "original_date": getattr(message, "date", None),
                "original_link": _message_link(chat, chat_id, message_id),
                "updated_at": datetime.now(timezone.utc),
            }},
        )
        current = await audit_db.find_one({"event_key": event_key}) or current

        # Forward claim: only one worker can move pending -> attempting.
        audit_message_id = current.get("audit_message_id")
        if not audit_message_id:
            claim = await audit_db.update_one(
                {
                    "event_key": event_key,
                    "$or": [
                        {"forward_status": {"$in": ["pending", "retryable_failed"]}},
                        {"forward_status": {"$exists": False}},
                    ],
                },
                {"$set": {"forward_status": "attempting",
                           "forward_attempted_at": datetime.now(timezone.utc)}},
            )
            if claim.modified_count:
                try:
                    forwarded = await app.forward_messages(
                        chat_id=config.AUDIT_CHANNEL_ID,
                        from_chat_id=int(chat_id),
                        message_ids=int(message_id),
                    )
                    if isinstance(forwarded, (list, tuple)):
                        forwarded = forwarded[0] if forwarded else None
                    audit_message_id = getattr(forwarded, "id", None)
                    if not audit_message_id:
                        raise RuntimeError("Telegram forward returned no message ID")
                    await audit_db.update_one(
                        {"event_key": event_key},
                        {"$set": {
                            "audit_channel_id": int(config.AUDIT_CHANNEL_ID),
                            "audit_message_id": int(audit_message_id),
                            "forward_status": "sent",
                            "forwarded_at": datetime.now(timezone.utc),
                            "updated_at": datetime.now(timezone.utc),
                        }},
                    )
                except (FloodWait, RPCError) as exc:
                    await audit_db.update_one(
                        {"event_key": event_key},
                        {"$set": {"forward_status": "retryable_failed",
                                   "last_forward_error": type(exc).__name__,
                                   "updated_at": datetime.now(timezone.utc)}},
                    )
                    await _send_failure_alert(app, current, f"Forward failed: {type(exc).__name__}")
                    result["status"] = "forward_failed"
                    return result
                except Exception as exc:
                    # Network timeout / unknown outcome: Telegram may have
                    # accepted the forward. Do not auto-forward a duplicate.
                    await audit_db.update_one(
                        {"event_key": event_key},
                        {"$set": {"forward_status": "uncertain",
                                   "last_forward_error": type(exc).__name__,
                                   "updated_at": datetime.now(timezone.utc)}},
                    )
                    await _send_failure_alert(app, current, f"Forward outcome uncertain: {type(exc).__name__}")
                    result["status"] = "forward_uncertain"
                    return result
            else:
                current = await audit_db.find_one({"event_key": event_key}) or current
                audit_message_id = current.get("audit_message_id")
                if not audit_message_id:
                    state = current.get("forward_status", "pending")
                    if state == "attempting":
                        await audit_db.update_one(
                            {"event_key": event_key, "forward_status": "attempting"},
                            {"$set": {"forward_status": "uncertain",
                                       "updated_at": datetime.now(timezone.utc)}},
                        )
                        state = "uncertain"
                    result["status"] = f"forward_{state}"
                    if state in {"uncertain", "retryable_failed"}:
                        await _send_failure_alert(app, current, f"Forward state: {state}")
                    return result

        audit_chat = await app.get_chat(config.AUDIT_CHANNEL_ID)
        audit_link = _message_link(audit_chat, config.AUDIT_CHANNEL_ID, audit_message_id)
        result.update({"forwarded": True, "audit_link": audit_link, "status": "forwarded"})

        # Fetch the latest record so the immutable original reason/source are
        # used in the visible log, never the retry reason/source.
        current = await audit_db.find_one({"event_key": event_key}) or current
        if config.LOGGER_ID and not current.get("log_message_id"):
            claim = await audit_db.update_one(
                {
                    "event_key": event_key,
                    "$or": [
                        {"log_status": {"$in": ["pending", "retryable_failed"]}},
                        {"log_status": {"$exists": False}},
                    ],
                },
                {"$set": {"log_status": "attempting",
                           "log_attempted_at": datetime.now(timezone.utc)}},
            )
            if claim.modified_count:
                log_text = _format_log(
                    current,
                    audit_link,
                    current.get("original_link") or _message_link(chat, chat_id, message_id),
                )
                try:
                    log_message = await app.send_message(
                        chat_id=config.LOGGER_ID,
                        text=log_text,
                        disable_web_page_preview=True,
                    )
                    await audit_db.update_one(
                        {"event_key": event_key},
                        {"$set": {
                            "logs_chat_id": int(config.LOGGER_ID),
                            "log_message_id": int(log_message.id),
                            "log_status": "sent",
                            "logged_at": datetime.now(timezone.utc),
                            "updated_at": datetime.now(timezone.utc),
                        }},
                    )
                except (FloodWait, RPCError) as exc:
                    await audit_db.update_one(
                        {"event_key": event_key},
                        {"$set": {"log_status": "retryable_failed",
                                   "last_log_error": type(exc).__name__,
                                   "updated_at": datetime.now(timezone.utc)}},
                    )
                    await _send_failure_alert(app, current, f"Detail log failed: {type(exc).__name__}")
                    result["status"] = "log_failed"
                    return result
                except Exception as exc:
                    await audit_db.update_one(
                        {"event_key": event_key},
                        {"$set": {"log_status": "uncertain",
                                   "last_log_error": type(exc).__name__,
                                   "updated_at": datetime.now(timezone.utc)}},
                    )
                    await _send_failure_alert(app, current, f"Detail log outcome uncertain: {type(exc).__name__}")
                    result["status"] = "log_uncertain"
                    return result
            else:
                current = await audit_db.find_one({"event_key": event_key}) or current
                if not current.get("log_message_id"):
                    state = current.get("log_status", "pending")
                    if state == "attempting":
                        await audit_db.update_one(
                            {"event_key": event_key, "log_status": "attempting"},
                            {"$set": {"log_status": "uncertain",
                                       "updated_at": datetime.now(timezone.utc)}},
                        )
                        state = "uncertain"
                    result["status"] = f"log_{state}"
                    if state in {"uncertain", "retryable_failed"}:
                        await _send_failure_alert(app, current, f"Detail log state: {state}")
                    return result
        elif not config.LOGGER_ID:
            result["status"] = "forwarded_logs_group_unconfigured"
            return result

        current = await audit_db.find_one({"event_key": event_key}) or current
        result["logged"] = bool(current.get("log_message_id"))
        result["status"] = "complete" if result["logged"] else "forwarded"
        await audit_db.update_one(
            {"event_key": event_key},
            {"$set": {"archive_status": result["status"],
                       "updated_at": datetime.now(timezone.utc)}},
        )
        return result

    except Exception as exc:
        log.warning(
            "Deletion audit failed chat=%s message=%s: %s: %s",
            chat_id, message_id, type(exc).__name__, exc,
        )
        try:
            await audit_db.update_one(
                {"event_key": event_key},
                {"$set": {
                    "archive_status": "failed",
                    "last_error": type(exc).__name__,
                    "updated_at": datetime.now(timezone.utc),
                }},
                upsert=True,
            )
        except Exception as db_exc:
            log.error("Could not persist failed deletion audit: %s", type(db_exc).__name__)
        await _send_failure_alert(app, record, f"Audit processing failed: {type(exc).__name__}")
        result["status"] = "failed"
        return result
