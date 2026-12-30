import asyncio
import html
import logging
import re
import time
from typing import Any

from maxapi.enums.parse_mode import ParseMode

from app.runtime import get_runtime

logger = logging.getLogger(__name__)

_USER_LOCKS: dict[int, asyncio.Lock] = {}
_USER_LOCK_TS: dict[int, float] = {}
_RATE_LIMIT_TS: dict[tuple[str, int], float] = {}
_GC_MAX_ENTRIES = 1000
_GC_TTL_SEC = 1800.0

_REF_PAYLOAD_RE = re.compile(r"^ref_(\d{1,20})$")

ALLOWED_MAX_HTML_TAGS = frozenset({"b", "strong", "i", "em", "u", "ins", "s", "del", "code", "pre", "a"})
_HTML_TOKEN_RE = re.compile(
    r"(</(?:b|strong|i|em|u|ins|s|del|code|pre|a)>|"
    r"<(?:b|strong|i|em|u|ins|s|del|code|pre)>|"
    r"<a\s+href=\"https?://[^\"]+\">|"
    r"&[A-Za-z0-9#]+;|"
    r"[^<&]+|"
    r"[<&])",
    re.IGNORECASE,
)
_HTML_TAG_NAME_RE = re.compile(r"^<(/?)([A-Za-z]+)")


def h(value: Any) -> str:
    """Safely escapes dynamic/user text before inserting into ParseMode.HTML messages."""
    return html.escape("" if value is None else str(value), quote=False)


def safe_parse_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or len(s) > 20:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def extract_start_payload(event: Any) -> str | None:
    """Extracts deep-link start payload from BotStarted.payload or '/start <payload>'."""
    payload = getattr(event, "payload", None)
    if isinstance(payload, str) and payload.strip():
        return payload.strip()

    msg = getattr(event, "message", None)
    body = getattr(msg, "body", None) if msg is not None else None
    text = getattr(body, "text", None) if body is not None else None
    if isinstance(text, str) and text.strip().startswith("/start"):
        parts = text.strip().split(maxsplit=1)
        if len(parts) == 2 and parts[1].strip():
            return parts[1].strip()
    return None


def parse_referrer_id(payload: str | None) -> int | None:
    """Parses 'ref_<user_id>' payload into integer referrer max_user_id."""
    if not payload:
        return None
    m = _REF_PAYLOAD_RE.fullmatch(payload.strip())
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def is_private_chat(event: Any, chat_id: int) -> bool:
    """
    Returns True only for 1-on-1 private dialogs with the bot.
    Rejects group/channel chats (negative chat_id or non-'dialog' chat_type).
    """
    if int(chat_id) <= 0:
        return False

    chat_type = getattr(event, "chat_type", None)
    if chat_type is None:
        msg = getattr(event, "message", None)
        recipient = getattr(msg, "recipient", None) if msg is not None else None
        chat_type = getattr(recipient, "chat_type", None) if recipient is not None else None

    if chat_type is not None:
        raw_type = str(getattr(chat_type, "value", chat_type)).strip().lower()
        if raw_type and raw_type not in {"dialog", "private", "chat_type.dialog"}:
            return False

    return True


def safe_truncate_html(text: str, max_len: int = 4000) -> str:
    """
    Truncates HTML text to <= max_len characters without splitting allowed MAX HTML
    tags or entities (&amp;, &#128512;), never treats raw '< ... >' as HTML tags,
    and closes all open tags in proper LIFO order.
    """
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text

    out: list[tuple[str, str]] = []
    open_tags: list[str] = []
    cur_len = 0
    ellipsis = "…"

    def closing_len(tags: list[str]) -> int:
        return sum(len(t) + 3 for t in tags)

    for m in _HTML_TOKEN_RE.finditer(text):
        tok = m.group(0)
        tm = _HTML_TAG_NAME_RE.match(tok) if (tok.startswith("<") and tok.endswith(">")) else None
        if tm and tm.group(2).lower() in ALLOWED_MAX_HTML_TAGS:
            is_close = bool(tm.group(1))
            tag_name = tm.group(2).lower()
            if is_close:
                if open_tags and open_tags[-1] == tag_name:
                    if cur_len + len(tok) <= max_len:
                        out.append(("close", tok))
                        cur_len += len(tok)
                        open_tags.pop()
                continue
            new_close_cost = closing_len(open_tags) + len(tag_name) + 3
            if cur_len + len(tok) + len(ellipsis) + new_close_cost > max_len:
                break
            out.append(("open", tok))
            cur_len += len(tok)
            open_tags.append(tag_name)
        elif tok.startswith("&") and tok.endswith(";"):
            if cur_len + len(tok) + len(ellipsis) + closing_len(open_tags) > max_len:
                break
            out.append(("entity", tok))
            cur_len += len(tok)
        else:
            safe_tok = html.escape(tok, quote=False) if ("<" in tok or ">" in tok) else tok
            reserve = len(ellipsis) + closing_len(open_tags)
            avail = max_len - cur_len - reserve
            if avail <= 0:
                break
            if len(safe_tok) <= avail:
                out.append(("text", safe_tok))
                cur_len += len(safe_tok)
            else:
                snippet = safe_tok[:avail].rstrip()
                snippet = re.sub(r"&[A-Za-z0-9#]*$", "", snippet)
                if snippet:
                    out.append(("text", snippet))
                    cur_len += len(snippet)
                break

    while out and out[-1][0] == "text" and not out[-1][1].strip():
        _, dropped = out.pop()
        cur_len -= len(dropped)

    if out and out[-1][0] == "text":
        stripped = out[-1][1].rstrip()
        stripped = re.sub(r"&[A-Za-z0-9#]*$", "", stripped)
        cur_len -= len(out[-1][1]) - len(stripped)
        if stripped:
            out[-1] = ("text", stripped)
        else:
            out.pop()

    while out and (cur_len + len(ellipsis) + closing_len(open_tags) > max_len):
        kind, tok = out.pop()
        cur_len -= len(tok)
        if kind == "open" and open_tags:
            open_tags.pop()
        elif kind == "close":
            tm = _HTML_TAG_NAME_RE.match(tok)
            if tm:
                open_tags.append(tm.group(2).lower())

    closing = "".join(f"</{t}>" for t in reversed(open_tags))
    body = "".join(tok for _, tok in out)
    if len(body) + len(ellipsis) + len(closing) <= max_len:
        return f"{body}{ellipsis}{closing}"
    return ellipsis[:max_len]


def _gc_in_memory_state(now: float) -> None:
    if len(_RATE_LIMIT_TS) > _GC_MAX_ENTRIES:
        stale_keys = [k for k, ts in _RATE_LIMIT_TS.items() if now - ts > _GC_TTL_SEC]
        for k in stale_keys:
            _RATE_LIMIT_TS.pop(k, None)

    if len(_USER_LOCKS) > _GC_MAX_ENTRIES:
        stale_uids = [
            uid
            for uid, ts in list(_USER_LOCK_TS.items())
            if now - ts > _GC_TTL_SEC and uid in _USER_LOCKS and not _USER_LOCKS[uid].locked()
        ]
        for uid in stale_uids:
            _USER_LOCKS.pop(uid, None)
            _USER_LOCK_TS.pop(uid, None)


def get_user_lock(user_id: int) -> asyncio.Lock:
    now = time.monotonic()
    _gc_in_memory_state(now)
    lock = _USER_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _USER_LOCKS[user_id] = lock
    _USER_LOCK_TS[user_id] = now
    return lock


def is_debounced(action: str, user_id: int, window_sec: float = 1.5) -> bool:
    """Returns True if the same (action, user_id) was triggered within window_sec."""
    now = time.monotonic()
    _gc_in_memory_state(now)
    key = (action, user_id)
    last = _RATE_LIMIT_TS.get(key, 0.0)
    if now - last < window_sec:
        return True
    _RATE_LIMIT_TS[key] = now
    return False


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

    msg = getattr(obj, "message", None)
    if msg is not None and msg is not obj:
        mid = extract_mid(msg)
        if mid:
            return mid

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

    if not isinstance(message_or_id, str) and hasattr(message_or_id, "delete"):
        try:
            await message_or_id.delete()
            return True
        except Exception as e:
            logger.debug("message.delete() failed, trying bot.delete_message: %s", e)

    mid = extract_mid(message_or_id)
    if not mid:
        return False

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
    safe_text = safe_truncate_html(text, 4000) if parse_mode == ParseMode.HTML else text[:4000]
    att_arg = [] if attachments is None else attachments

    if source_message is not None and hasattr(source_message, "edit"):
        try:
            await source_message.edit(
                text=safe_text,
                attachments=att_arg,
                parse_mode=parse_mode,
            )
            return extract_mid(source_message)
        except Exception as e:
            logger.debug("source_message.edit() failed, trying fallback: %s", e)

    target_mid = message_id or extract_mid(source_message)
    if target_mid and hasattr(bot, "edit_message"):
        try:
            await bot.edit_message(
                message_id=target_mid,
                text=safe_text,
                attachments=att_arg,
                parse_mode=parse_mode,
            )
            return target_mid
        except Exception as e:
            logger.debug("bot.edit_message(message_id=%s) failed, sending new: %s", target_mid, e)

    send_kwargs: dict[str, Any] = {
        "chat_id": chat_id,
        "text": safe_text,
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
    safe_text = safe_truncate_html(text, 4000) if parse_mode == ParseMode.HTML else text[:4000]
    if old_message is not None:
        await delete_msg_safe(bot, old_message, chat_id=chat_id)
    elif old_message_id:
        await delete_msg_safe(bot, old_message_id, chat_id=chat_id)

    send_kwargs: dict[str, Any] = {
        "chat_id": chat_id,
        "text": safe_text,
        "parse_mode": parse_mode,
    }
    if attachments:
        send_kwargs["attachments"] = attachments

    sent = await bot.send_message(**send_kwargs)
    return extract_mid(sent)
