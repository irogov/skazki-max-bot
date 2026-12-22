import logging
from typing import Any

from maxapi.enums.parse_mode import ParseMode

from app.runtime import get_runtime

logger = logging.getLogger(__name__)


def get_bot(event: Any):
    return getattr(event, "bot", None) or get_runtime().bot


def extract_context(event: Any) -> tuple[int, int, str | None]:
    """Safely extracts (chat_id, user_id, first_name) from any maxapi event."""
    chat_id = None
    user_id = None
    first_name = None

    if hasattr(event, "get_ids"):
        try:
            chat_id, user_id = event.get_ids()
        except Exception:
            pass

    if getattr(event, "chat_id", None) is not None:
        chat_id = event.chat_id

    if getattr(event, "message", None) is not None:
        recipient = getattr(event.message, "recipient", None)
        if chat_id is None and recipient is not None:
            chat_id = getattr(recipient, "chat_id", None)
        sender = getattr(event.message, "sender", None)
        if sender is not None:
            if user_id is None:
                user_id = getattr(sender, "user_id", None)
            first_name = getattr(sender, "first_name", None)

    if getattr(event, "callback", None) is not None:
        cb_user = getattr(event.callback, "user", None)
        if cb_user is not None:
            user_id = getattr(cb_user, "user_id", user_id)
            first_name = getattr(cb_user, "first_name", first_name)

    if getattr(event, "user", None) is not None:
        user_id = getattr(event.user, "user_id", user_id)
        first_name = getattr(event.user, "first_name", first_name)

    if chat_id is None or user_id is None:
        raise ValueError(f"Could not extract chat_id/user_id from event {type(event).__name__}")

    return int(chat_id), int(user_id), first_name


def extract_mid(obj: Any) -> str | None:
    """Extracts MAX message ID (mid) from Message, SendMessageResult, or event."""
    if obj is None:
        return None
    if isinstance(obj, str):
        return obj

    # SendMessageResult or event wrapper -> .message
    msg = getattr(obj, "message", None)
    if msg is not None and msg is not obj:
        mid = extract_mid(msg)
        if mid:
            return mid

    # Message -> .body.mid
    body = getattr(obj, "body", None)
    if body is not None:
        mid = getattr(body, "mid", None)
        if mid:
            return str(mid)

    for attr in ("mid", "message_id", "id"):
        val = getattr(obj, attr, None)
        if isinstance(val, str) and val:
            return val
    return None


async def delete_msg_safe(
    bot: Any,
    message_or_id: Any,
    chat_id: int | None = None,
) -> bool:
    """Safely deletes a bot message by Message object or mid without raising."""
    if not message_or_id:
        return False

    # 1. Try Message.delete() if an object was provided
    if not isinstance(message_or_id, str) and hasattr(message_or_id, "delete"):
        try:
            await message_or_id.delete()
            return True
        except Exception as e:
            logger.debug("message.delete() failed, trying bot.delete_message: %s", e)

    mid = extract_mid(message_or_id)
    if not mid:
        return False

    # 2. Try bot.delete_message(message_id=mid)
    try:
        await bot.delete_message(message_id=mid)
        return True
    except TypeError:
        if chat_id is not None:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=mid)
                return True
            except Exception as e:
                logger.debug("bot.delete_message(chat_id, message_id) failed: %s", e)
    except Exception as e:
        logger.debug("bot.delete_message(message_id=%s) failed: %s", mid, e)

    return False


async def edit_or_send(
    bot: Any,
    chat_id: int,
    text: str,
    attachments: list[Any] | None = None,
    parse_mode: ParseMode = ParseMode.HTML,
    source_message: Any = None,
    message_id: str | None = None,
) -> str | None:
    """
    Edits the existing UI message in place; automatically falls back to sending
    a new message if the old message cannot be edited (e.g. older than 7 days
    or already deleted). Returns the active message ID (mid).
    """
    # Empty list explicitly clears buttons/attachments in MAX API
    att_arg = [] if attachments is None else attachments

    # 1. Preferred: edit callback's source Message directly
    if source_message is not None and hasattr(source_message, "edit"):
        try:
            await source_message.edit(
                text=text,
                attachments=att_arg,
                parse_mode=parse_mode,
            )
            return extract_mid(source_message)
        except Exception as e:
            logger.debug("source_message.edit() failed, trying fallback: %s", e)

    # 2. Fallback: edit by message_id via bot.edit_message
    target_mid = message_id or extract_mid(source_message)
    if target_mid and hasattr(bot, "edit_message"):
        try:
            await bot.edit_message(
                message_id=target_mid,
                text=text,
                attachments=att_arg,
                parse_mode=parse_mode,
            )
            return target_mid
        except Exception as e:
            logger.debug("bot.edit_message(message_id=%s) failed, sending new: %s", target_mid, e)

    # 3. Last resort: send a fresh message
    send_kwargs: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": parse_mode,
    }
    if att_arg:
        send_kwargs["attachments"] = att_arg
    sent = await bot.send_message(**send_kwargs)
    return extract_mid(sent)


async def send_fresh_ui(
    bot: Any,
    chat_id: int,
    text: str,
    attachments: list[Any] | None = None,
    parse_mode: ParseMode = ParseMode.HTML,
    old_message: Any = None,
    old_message_id: str | None = None,
) -> str | None:
    """
    Deletes the previous UI message (if any) and sends a fresh UI message at the
    bottom of the chat (used after manual user text input or after sending content).
    """
    if old_message is not None:
        await delete_msg_safe(bot, old_message, chat_id=chat_id)
    elif old_message_id:
        await delete_msg_safe(bot, old_message_id, chat_id=chat_id)

    send_kwargs: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": parse_mode,
    }
    if attachments:
        send_kwargs["attachments"] = attachments

    sent = await bot.send_message(**send_kwargs)
    return extract_mid(sent)
