import asyncio
import logging
import math
import shutil
import time
from pathlib import Path

from maxapi import F, Router
from maxapi.enums.parse_mode import ParseMode
from maxapi.types import BotStarted, Command, InputMedia, MessageCallback, MessageCreated

from app.runtime import get_runtime
from database.connection import get_db_connection
from database.crud import (
    add_credits,
    consume_credit,
    count_user_tales,
    delete_generated_tale,
    ensure_user,
    get_admin_stats,
    get_referral_stats,
    get_session,
    get_ui_message_id,
    get_user_credits,
    get_user_tale,
    get_user_used_images,
    is_user_banned,
    list_user_tales,
    refund_credit,
    reset_wizard,
    reward_referrer_if_eligible,
    save_generated_tale,
    save_ui_message_id,
    set_session,
    set_user_banned,
    set_user_credits,
)
from handlers.helpers import (
    delete_msg_safe,
    edit_or_send,
    extract_context,
    extract_start_payload,
    get_bot,
    get_user_lock,
    h,
    is_debounced,
    is_private_chat,
    parse_referrer_id,
    safe_parse_int,
    send_fresh_ui,
)
from handlers.payments import (
    STATE_WAIT_RECEIPT_EMAIL,
    reconcile_user_pending_payments,
    submit_receipt_email_and_create_invoice,
)
from keyboards.kb import (
    after_tale_kb,
    age_kb,
    confirm_wizard_kb,
    custom_problem_kb,
    email_input_kb,
    extra_detail_kb,
    gender_kb,
    main_menu_kb,
    name_input_kb,
    problem_kb,
    referral_kb,
    shop_kb,
    single_tale_kb,
    tales_list_kb,
)
from lexicon.lexicon import (
    FREE_TEXT_HINT,
    WELCOME_BACK,
    WELCOME_NEW,
    WELCOME_NEW_REFERRED,
    build_help_text,
    build_no_credits_text,
    format_balance_word,
    format_referral_text,
)
from services.assets_manager import pick_illustration, resolve_illustration
from services.fairytale import (
    generate_personalized_story,
    is_valid_child_name,
    parse_children_names,
    prepare_book,
)
from services.fairytale_properties import AGE_GROUPS, PROBLEM_TOPICS
from services.payment_service import TARIFF_PACKS, get_min_pack_price_rub
from services.pdf_builder import build_tale_pdf

logger = logging.getLogger(__name__)
user_router = Router()

STATE_WAIT_NAME = "wait_child_name"
STATE_WAIT_CUSTOM_PROBLEM = "wait_custom_problem"
STATE_WAIT_EXTRA = "wait_extra_detail"

KNOWN_COMMANDS = frozenset({"/start", "/help", "/admin", "/grant_tales", "/revoke_tales", "/ban", "/unban"})

_START_LOCKS: dict[int, asyncio.Lock] = {}
_LAST_START_TS: dict[int, float] = {}
START_DEBOUNCE_SEC = 10.0
_START_GC_MAX = 1000
_START_GC_TTL = 1800.0

_BUSY_GENERATING: set[int] = set()
_BUSY_PDF: set[int] = set()

TALES_PER_PAGE = 6
MAX_NAME_RAW_LEN = 60
MAX_NAME_ESCAPED_LEN = 90
MAX_PROBLEM_ESCAPED_LEN = 450
MAX_EXTRA_ESCAPED_LEN = 250
VALID_GENDERS = frozenset({"boy", "girl", "group"})


def has_active_generations() -> bool:
    return bool(_BUSY_GENERATING or _BUSY_PDF)


def _gc_start_maps(now: float) -> None:
    if len(_LAST_START_TS) > _START_GC_MAX:
        stale = [
            uid
            for uid, ts in list(_LAST_START_TS.items())
            if now - ts > _START_GC_TTL and (uid not in _START_LOCKS or not _START_LOCKS[uid].locked())
        ]
        for uid in stale:
            _LAST_START_TS.pop(uid, None)
            _START_LOCKS.pop(uid, None)


def _is_admin(user_id: int) -> bool:
    admins = get_runtime().config.bot.admin_user_ids
    return bool(admins) and int(user_id) in admins


def _menu_kb():
    return main_menu_kb(show_referral=get_runtime().is_referral_active())


async def _user_can_earn_referral(user_id: int) -> tuple[bool, int]:
    rt = get_runtime()
    if not rt.is_referral_active():
        return False, 0
    async with get_db_connection() as conn:
        stats = await get_referral_stats(conn, user_id, rt.config.bot.referral_bonus_tales)
    can_earn = stats["rewarded_count"] < rt.config.bot.referral_max_rewards
    return can_earn, rt.config.bot.referral_bonus_tales


def _draft_has_age(draft: dict) -> bool:
    return draft.get("age_group") in AGE_GROUPS


def _draft_has_gender(draft: dict) -> bool:
    return _draft_has_age(draft) and draft.get("child_gender") in VALID_GENDERS


def _draft_has_name(draft: dict) -> bool:
    return _draft_has_gender(draft) and isinstance(draft.get("child_name"), str) and bool(draft["child_name"].strip())


def _draft_is_ready(draft: dict) -> bool:
    return (
        _draft_has_name(draft)
        and draft.get("problem_topic") in PROBLEM_TOPICS
        and isinstance(draft.get("problem_text"), str)
        and bool(draft["problem_text"].strip())
    )


def _drop_keys(draft: dict, *keys: str) -> None:
    for k in keys:
        draft.pop(k, None)


def _gender_label(child_gender: str) -> str:
    if child_gender == "boy":
        return "мальчик"
    if child_gender == "girl":
        return "девочка"
    return "несколько детей"


def _name_prompt_text(gender: str) -> str:
    if gender == "group":
        return (
            "✍️ Напишите <b>имена детей</b> в именительном падеже через «и» "
            "(например: <i>Аня и Ярик</i> или <i>Тимур, Айнур и Эмир</i>):"
        )
    return (
        "✍️ Напишите <b>имя ребёнка</b> в именительном падеже "
        "(например: <i>Маша</i> или <i>Артёмка</i>).\n"
        "<i>Если сказка для нескольких детей, перечислите имена через «и».</i>"
    )


def _extra_prompt_text() -> str:
    return (
        "4️⃣ <b>Шаг 4 из 4 (по желанию).</b>\n"
        "Напишите любимую игрушку, питомца или увлечение ребёнка "
        "(например: <i>«чёрный кот Барсик»</i> или <i>«синий трактор»</i>) — мы вплетём это в сюжет!\n\n"
        "Или нажмите «Пропустить»."
    )


def _summary_text(draft: dict) -> str:
    age_cfg = AGE_GROUPS.get(draft["age_group"], AGE_GROUPS[2])
    age_label = age_cfg["label"]
    extra = draft.get("extra_detail") or "не указано"
    names = parse_children_names(draft["child_name"])
    is_multi = len(names) > 1 or draft["child_gender"] == "group"
    hero_str = h(draft["child_name"]) if is_multi else f"{h(draft['child_name'])} ({_gender_label(draft['child_gender'])})"
    return (
        "📋 <b>Проверьте данные для сказки:</b>\n\n"
        f"• <b>Возраст:</b> {h(age_label)}\n"
        f"• <b>Для кого:</b> {hero_str}\n"
        f"• <b>Ситуация:</b> {h(draft['problem_text'])}\n"
        f"• <b>Любимая деталь:</b> {h(extra)}\n\n"
        "Всё верно? Запускаем волшебство!"
    )


async def _send_stale_wizard_notice(bot, chat_id: int, user_id: int, source_message=None, old_mid: str | None = None) -> None:
    if source_message is not None:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="⚠️ Анкета устарела. Давайте заполним заново!",
            attachments=[_menu_kb()],
            source_message=source_message,
        )
    else:
        mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text="⚠️ Анкета устарела. Давайте заполним заново!",
            attachments=[_menu_kb()],
            old_message_id=old_mid,
        )
    async with get_db_connection() as conn:
        await reset_wizard(conn, user_id, ui_message_id=mid)


async def _render_home(
    bot,
    chat_id: int,
    user_id: int,
    first_name: str | None,
    source_message=None,
    referrer_id: int | None = None,
):
    rt = get_runtime()
    async with get_db_connection() as conn:
        user_row, is_new = await ensure_user(
            conn,
            user_id,
            first_name,
            rt.config.bot.free_tales_on_start,
            chat_id=chat_id,
            referred_by=referrer_id,
            invited_bonus=rt.config.bot.referral_invited_bonus,
        )
        if user_row["is_banned"]:
            return
        old_mid = await get_ui_message_id(conn, user_id)

    if is_new:
        logger.info(
            "EVENT | user_registered | user_id=%s | referrer_id=%s | credits=%s",
            user_id,
            user_row["referred_by"],
            user_row["credits"],
        )

    credits_text = format_balance_word(user_row["credits"])
    if is_new:
        show_ref_welcome = bool(user_row.get("referral_applied") and rt.config.bot.referral_invited_bonus > 0)
        template = WELCOME_NEW_REFERRED if show_ref_welcome else WELCOME_NEW
    else:
        template = WELCOME_BACK
    text = template.format(credits_text=credits_text)

    if source_message is not None:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=text,
            attachments=[_menu_kb()],
            parse_mode=ParseMode.HTML,
            source_message=source_message,
        )
    else:
        mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=text,
            attachments=[_menu_kb()],
            parse_mode=ParseMode.HTML,
            old_message_id=old_mid,
        )

    async with get_db_connection() as conn:
        await reset_wizard(conn, user_id, ui_message_id=mid)


async def _send_pdf_file_only(
    bot,
    chat_id: int,
    title: str,
    tale_text: str,
    child_name: str,
    image_path: Path | None,
    bot_link: str,
    caption: str,
) -> float:
    t0 = time.monotonic()
    pdf_path = await asyncio.to_thread(
        build_tale_pdf,
        title=title,
        tale_text=tale_text,
        child_name=child_name,
        image_path=image_path,
        bot_link=bot_link,
    )
    build_sec = time.monotonic() - t0
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            attachments=[InputMedia(path=str(pdf_path))],
            parse_mode=ParseMode.HTML,
        )
    finally:
        shutil.rmtree(pdf_path.parent, ignore_errors=True)
    return build_sec


async def _notify_referrer_bonus(bot, reward_info: dict, invited_user_id: int) -> None:
    referrer_chat_id = reward_info.get("referrer_chat_id")
    if not referrer_chat_id or int(referrer_chat_id) <= 0:
        return
    try:
        bonus_word = format_balance_word(reward_info["bonus"])
        bal_word = format_balance_word(reward_info["new_balance"])
        cnt = reward_info["referrals_count"]
        max_r = reward_info["max_rewards"]
        await bot.send_message(
            chat_id=int(referrer_chat_id),
            text=(
                "🎉 <b>Бонус за друга!</b>\n\n"
                "По вашей ссылке-приглашению только что создали первую сказку.\n"
                f"Вам начислено: <b>+{bonus_word}</b> ({cnt}/{max_r} бонусов получено).\n"
                f"Текущий баланс: <b>{bal_word}</b>."
            ),
            attachments=[_menu_kb()],
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        logger.warning(
            "Could not notify referrer %s about reward for invited %s",
            reward_info.get("referrer_id"),
            invited_user_id,
        )


# ---------- Вход и команды (строго личные диалоги) ----------

async def _handle_start_dedup(event) -> None:
    chat_id, user_id, first_name = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    payload = extract_start_payload(event)
    referrer_id = parse_referrer_id(payload)

    now = time.monotonic()
    _gc_start_maps(now)
    lock = _START_LOCKS.setdefault(user_id, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        if now - _LAST_START_TS.get(user_id, 0.0) < START_DEBOUNCE_SEC:
            logger.info("Skipped duplicate start event for user %s", user_id)
            return
        _LAST_START_TS[user_id] = now
        await _render_home(
            get_bot(event),
            chat_id,
            user_id,
            first_name,
            source_message=None,
            referrer_id=referrer_id,
        )


@user_router.bot_started()
async def on_bot_started(event: BotStarted):
    await _handle_start_dedup(event)


@user_router.message_created(Command("start"))
async def cmd_start(event: MessageCreated):
    await _handle_start_dedup(event)


@user_router.message_created(Command("help"))
async def cmd_help(event: MessageCreated):
    chat_id, user_id, first_name = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    bot = get_bot(event)
    rt = get_runtime()
    async with get_db_connection() as conn:
        user_row, _ = await ensure_user(
            conn,
            user_id,
            first_name,
            rt.config.bot.free_tales_on_start,
            chat_id=chat_id,
        )
        if user_row["is_banned"]:
            return
        old_mid = await get_ui_message_id(conn, user_id)

    mid = await send_fresh_ui(
        bot=bot,
        chat_id=chat_id,
        text=build_help_text(show_referral=rt.is_referral_active()),
        attachments=[_menu_kb()],
        parse_mode=ParseMode.HTML,
        old_message_id=old_mid,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


# ---------- Админ-команды (fail-closed по ADMIN_USER_IDS, только в ЛС) ----------

@user_router.message_created(Command("admin"))
async def cmd_admin(event: MessageCreated):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id) or not _is_admin(user_id):
        return
    bot = get_bot(event)
    async with get_db_connection() as conn:
        stats = await get_admin_stats(conn)

    text = (
        "🛠 <b>Админ-панель «Сказки и байки»</b>\n\n"
        f"• Пользователей: <b>{stats['total_users']}</b> (активных: {stats['active_users']}, бан: {stats['banned_users']})\n"
        f"• Рефералов: пришли <b>{stats['referred_users']}</b>, начислено бонусов: <b>{stats['rewarded_referrals']}</b>\n"
        f"• Сгенерировано сказок: <b>{stats['total_tales']}</b>\n"
        f"• Оплат: <b>{stats['paid_count']}</b> на сумму <b>{stats['revenue_rub']} ₽</b> "
        f"(pending: {stats['pending_count']})\n\n"
        "<b>Команды:</b>\n"
        "<code>/grant_tales USER_ID COUNT</code> — начислить сказки (0 = сбросить в 0)\n"
        "<code>/revoke_tales USER_ID</code> — обнулить баланс\n"
        "<code>/ban USER_ID</code> / <code>/unban USER_ID</code>"
    )
    await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML)


@user_router.message_created(Command("grant_tales"))
async def cmd_grant_tales(event: MessageCreated):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id) or not _is_admin(user_id):
        return
    bot = get_bot(event)
    raw = (getattr(getattr(event.message, "body", None), "text", None) or "").strip()
    parts = raw.split()
    target_uid = safe_parse_int(parts[1] if len(parts) > 1 else None)
    count = safe_parse_int(parts[2] if len(parts) > 2 else None)
    if target_uid is None or count is None or count < 0 or count > 1000:
        await bot.send_message(
            chat_id=chat_id,
            text="Использование: <code>/grant_tales USER_ID COUNT</code> (0 = обнулить баланс).",
            parse_mode=ParseMode.HTML,
        )
        return

    async with get_db_connection() as conn:
        if count == 0:
            new_bal = await set_user_credits(conn, target_uid, 0)
        else:
            new_bal = await add_credits(conn, target_uid, count)

    if new_bal is None:
        await bot.send_message(chat_id=chat_id, text=f"Пользователь {target_uid} не найден в БД.")
        return
    logger.info("EVENT | admin_grant_tales | admin_id=%s | target=%s | count=%s | new_bal=%s", user_id, target_uid, count, new_bal)
    await bot.send_message(
        chat_id=chat_id,
        text=f"✅ Готово. Пользователь <code>{target_uid}</code>: баланс <b>{format_balance_word(new_bal)}</b>.",
        parse_mode=ParseMode.HTML,
    )


@user_router.message_created(Command("revoke_tales"))
async def cmd_revoke_tales(event: MessageCreated):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id) or not _is_admin(user_id):
        return
    bot = get_bot(event)
    raw = (getattr(getattr(event.message, "body", None), "text", None) or "").strip()
    parts = raw.split()
    target_uid = safe_parse_int(parts[1] if len(parts) > 1 else None)
    if target_uid is None:
        await bot.send_message(
            chat_id=chat_id,
            text="Использование: <code>/revoke_tales USER_ID</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    async with get_db_connection() as conn:
        new_bal = await set_user_credits(conn, target_uid, 0)
    if new_bal is None:
        await bot.send_message(chat_id=chat_id, text=f"Пользователь {target_uid} не найден в БД.")
        return
    logger.info("EVENT | admin_revoke_tales | admin_id=%s | target=%s", user_id, target_uid)
    await bot.send_message(
        chat_id=chat_id,
        text=f"✅ Баланс пользователя <code>{target_uid}</code> обнулён (0 сказок).",
        parse_mode=ParseMode.HTML,
    )


@user_router.message_created(Command("ban"))
async def cmd_ban(event: MessageCreated):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id) or not _is_admin(user_id):
        return
    bot = get_bot(event)
    raw = (getattr(getattr(event.message, "body", None), "text", None) or "").strip()
    parts = raw.split()
    target_uid = safe_parse_int(parts[1] if len(parts) > 1 else None)
    if target_uid is None or target_uid == user_id:
        await bot.send_message(chat_id=chat_id, text="Использование: <code>/ban USER_ID</code>", parse_mode=ParseMode.HTML)
        return
    async with get_db_connection() as conn:
        ok = await set_user_banned(conn, target_uid, True)
    logger.info("EVENT | admin_ban | admin_id=%s | target=%s | ok=%s", user_id, target_uid, ok)
    await bot.send_message(
        chat_id=chat_id,
        text=f"🚫 Пользователь <code>{target_uid}</code> заблокирован." if ok else f"Пользователь {target_uid} не найден.",
        parse_mode=ParseMode.HTML,
    )


@user_router.message_created(Command("unban"))
async def cmd_unban(event: MessageCreated):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id) or not _is_admin(user_id):
        return
    bot = get_bot(event)
    raw = (getattr(getattr(event.message, "body", None), "text", None) or "").strip()
    parts = raw.split()
    target_uid = safe_parse_int(parts[1] if len(parts) > 1 else None)
    if target_uid is None:
        await bot.send_message(chat_id=chat_id, text="Использование: <code>/unban USER_ID</code>", parse_mode=ParseMode.HTML)
        return
    async with get_db_connection() as conn:
        ok = await set_user_banned(conn, target_uid, False)
    logger.info("EVENT | admin_unban | admin_id=%s | target=%s | ok=%s", user_id, target_uid, ok)
    await bot.send_message(
        chat_id=chat_id,
        text=f"✅ Пользователь <code>{target_uid}</code> разблокирован." if ok else f"Пользователь {target_uid} не найден.",
        parse_mode=ParseMode.HTML,
    )


@user_router.message_callback(F.callback.payload == "menu:home")
async def cb_home(event: MessageCallback):
    chat_id, user_id, first_name = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    await _render_home(
        get_bot(event),
        chat_id,
        user_id,
        first_name,
        source_message=event.message,
    )


@user_router.message_callback(F.callback.payload == "menu:help")
async def cb_help(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return
    rt = get_runtime()
    mid = await edit_or_send(
        bot=get_bot(event),
        chat_id=chat_id,
        text=build_help_text(show_referral=rt.is_referral_active()),
        attachments=[_menu_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


# ---------- Реферальная программа ----------

@user_router.message_callback(F.callback.payload == "ref:open")
async def cb_referral_open(event: MessageCallback):
    chat_id, user_id, first_name = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        user_row, _ = await ensure_user(
            conn,
            user_id,
            first_name,
            rt.config.bot.free_tales_on_start,
            chat_id=chat_id,
        )
        if user_row["is_banned"]:
            return
        stats = await get_referral_stats(conn, user_id, rt.config.bot.referral_bonus_tales)

    ref_link = rt.get_referral_link(user_id)
    if not rt.config.bot.is_referral_enabled:
        text = format_referral_text(
            ref_link_escaped="",
            referrer_bonus=0,
            invited_bonus=0,
            max_rewards=0,
            invited_total=stats["invited_total"],
            rewarded_count=stats["rewarded_count"],
            credits_earned=stats["credits_earned"],
        )
    elif not ref_link:
        logger.error("EVENT | referral_link_unavailable | user_id=%s (bot_username unresolved)", user_id)
        text = (
            "🎁 <b>Реферальная ссылка временно недоступна</b>\n\n"
            "Не удалось сформировать персональную ссылку-приглашение. "
            "Попробуйте чуть позже или пополните баланс в разделе «💎 Купить сказки»."
        )
    else:
        logger.info(
            "EVENT | referral_screen_opened | user_id=%s | invited=%s | rewarded=%s",
            user_id,
            stats["invited_total"],
            stats["rewarded_count"],
        )
        text = format_referral_text(
            ref_link_escaped=h(ref_link),
            referrer_bonus=rt.config.bot.referral_bonus_tales,
            invited_bonus=rt.config.bot.referral_invited_bonus,
            max_rewards=rt.config.bot.referral_max_rewards,
            invited_total=stats["invited_total"],
            rewarded_count=stats["rewarded_count"],
            credits_earned=stats["credits_earned"],
        )

    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=text,
        attachments=[referral_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        await reset_wizard(conn, user_id, ui_message_id=mid)


# ---------- Пошаговая анкета создания сказки (всё в одном экране + «Назад») ----------

@user_router.message_callback(F.callback.payload == "wizard:start")
async def wizard_start(event: MessageCallback):
    chat_id, user_id, first_name = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        user_row, _ = await ensure_user(
            conn,
            user_id,
            first_name,
            rt.config.bot.free_tales_on_start,
            chat_id=chat_id,
        )
        if user_row["is_banned"]:
            return
        credits = user_row["credits"]

    if credits <= 0:
        newly = await reconcile_user_pending_payments(bot, user_id, chat_id=chat_id, notify=False)
        if newly > 0:
            async with get_db_connection() as conn:
                credits = await get_user_credits(conn, user_id)

    if credits <= 0:
        logger.info("EVENT | paywall_shown | user_id=%s | source=wizard_start", user_id)
        can_ref, ref_bonus = await _user_can_earn_referral(user_id)
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=build_no_credits_text(TARIFF_PACKS, show_referral=can_ref, referral_bonus=ref_bonus),
            attachments=[shop_kb(show_referral=can_ref, referral_bonus=ref_bonus)],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            await reset_wizard(conn, user_id, ui_message_id=mid)
        return

    logger.info("EVENT | wizard_start | user_id=%s | credits=%s", user_id, credits)
    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text="1️⃣ <b>Шаг 1 из 4.</b> Выберите возраст ребёнка:",
        attachments=[age_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        await reset_wizard(conn, user_id, ui_message_id=mid)


@user_router.message_callback(F.callback.payload.startswith("wizard:back:"))
async def wizard_back(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    parts = event.callback.payload.split(":", 2)
    target = parts[2] if len(parts) == 3 else ""
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return
        _, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)

    if target == "age":
        _drop_keys(draft, "age_group", "child_gender", "child_name", "problem_topic", "problem_text", "extra_detail")
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="1️⃣ <b>Шаг 1 из 4.</b> Выберите возраст ребёнка:",
            attachments=[age_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            if mid:
                draft["ui_message_id"] = mid
            await set_session(conn, user_id, None, draft)
        return

    if target == "gender":
        if not _draft_has_age(draft):
            await _send_stale_wizard_notice(bot, chat_id, user_id, source_message=event.message)
            return
        _drop_keys(draft, "child_gender", "child_name", "problem_topic", "problem_text", "extra_detail")
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="2️⃣ <b>Шаг 2 из 4.</b> Для кого пишем сказку?",
            attachments=[gender_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            if mid:
                draft["ui_message_id"] = mid
            await set_session(conn, user_id, None, draft)
        return

    if target == "name":
        if not _draft_has_gender(draft):
            await _send_stale_wizard_notice(bot, chat_id, user_id, source_message=event.message)
            return
        _drop_keys(draft, "child_name", "problem_topic", "problem_text", "extra_detail")
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=_name_prompt_text(draft["child_gender"]),
            attachments=[name_input_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            if mid:
                draft["ui_message_id"] = mid
            await set_session(conn, user_id, STATE_WAIT_NAME, draft)
        return

    if target == "topic":
        if not _draft_has_name(draft):
            await _send_stale_wizard_notice(bot, chat_id, user_id, source_message=event.message)
            return
        _drop_keys(draft, "problem_topic", "problem_text", "extra_detail")
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=(
                f"3️⃣ <b>Шаг 3 из 4.</b> О какой ситуации написать сказку ({h(draft['child_name'])})?\n"
                "Выберите из частых тем или нажмите «Своя ситуация»:"
            ),
            attachments=[problem_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            if mid:
                draft["ui_message_id"] = mid
            await set_session(conn, user_id, None, draft)
        return

    if target == "extra":
        if not _draft_is_ready(draft):
            await _send_stale_wizard_notice(bot, chat_id, user_id, source_message=event.message)
            return
        _drop_keys(draft, "extra_detail")
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=_extra_prompt_text(),
            attachments=[extra_detail_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            if mid:
                draft["ui_message_id"] = mid
            await set_session(conn, user_id, STATE_WAIT_EXTRA, draft)
        return


@user_router.message_callback(F.callback.payload.startswith("wizard:age:"))
async def wizard_age(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    parts = event.callback.payload.split(":", 2)
    age_group = safe_parse_int(parts[2] if len(parts) == 3 else None)
    if age_group is None or age_group not in AGE_GROUPS:
        return
    rt = get_runtime()

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return

    mid = await edit_or_send(
        bot=get_bot(event),
        chat_id=chat_id,
        text="2️⃣ <b>Шаг 2 из 4.</b> Для кого пишем сказку?",
        attachments=[gender_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        _, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)
        _drop_keys(draft, "child_gender", "child_name", "problem_topic", "problem_text", "extra_detail")
        draft["age_group"] = age_group
        if mid:
            draft["ui_message_id"] = mid
        await set_session(conn, user_id, None, draft)


@user_router.message_callback(F.callback.payload.startswith("wizard:gender:"))
async def wizard_gender(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    parts = event.callback.payload.split(":", 2)
    gender = parts[2] if len(parts) == 3 else ""
    if gender not in VALID_GENDERS:
        return
    rt = get_runtime()
    bot = get_bot(event)

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return
        _, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)

    if not _draft_has_age(draft):
        await _send_stale_wizard_notice(bot, chat_id, user_id, source_message=event.message)
        return

    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=_name_prompt_text(gender),
        attachments=[name_input_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        _drop_keys(draft, "child_name", "problem_topic", "problem_text", "extra_detail")
        draft["child_gender"] = gender
        if mid:
            draft["ui_message_id"] = mid
        await set_session(conn, user_id, STATE_WAIT_NAME, draft)


@user_router.message_callback(F.callback.payload.startswith("wizard:topic:"))
async def wizard_topic(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    parts = event.callback.payload.split(":", 2)
    topic_code = parts[2] if len(parts) == 3 else ""
    if topic_code not in PROBLEM_TOPICS:
        return
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return
        _, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)

    if not _draft_has_name(draft):
        await _send_stale_wizard_notice(bot, chat_id, user_id, source_message=event.message)
        return

    _drop_keys(draft, "problem_text", "extra_detail")
    if topic_code == "magic":
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=(
                "✍️ Опишите коротко <b>ситуацию или задачу</b>\n"
                "(например: <i>«не хочет делать уроки»</i>, <i>«боится идти к врачу»</i>):"
            ),
            attachments=[custom_problem_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            draft["problem_topic"] = topic_code
            if mid:
                draft["ui_message_id"] = mid
            await set_session(conn, user_id, STATE_WAIT_CUSTOM_PROBLEM, draft)
        return

    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=_extra_prompt_text(),
        attachments=[extra_detail_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        draft["problem_topic"] = topic_code
        draft["problem_text"] = PROBLEM_TOPICS[topic_code]["problem"]
        if mid:
            draft["ui_message_id"] = mid
        await set_session(conn, user_id, STATE_WAIT_EXTRA, draft)


@user_router.message_callback(F.callback.payload == "wizard:extra:skip")
async def wizard_skip_extra(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    rt = get_runtime()
    bot = get_bot(event)

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return
        _, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)

    if not _draft_is_ready(draft):
        await _send_stale_wizard_notice(bot, chat_id, user_id, source_message=event.message)
        return

    draft["extra_detail"] = None
    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=_summary_text(draft),
        attachments=[confirm_wizard_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        if mid:
            draft["ui_message_id"] = mid
        await set_session(conn, user_id, None, draft)


@user_router.message_callback(F.callback.payload == "wizard:generate")
async def wizard_generate(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    if user_id in _BUSY_GENERATING:
        await event.answer(notification="⏳ Сказка уже пишется, подождите немного...")
        return

    await event.answer(notification="🪄 Пишем сказку...")
    bot = get_bot(event)
    rt = get_runtime()

    _BUSY_GENERATING.add(user_id)
    try:
        abort_reason: str | None = None
        draft: dict = {}
        remaining: int = 0
        used_images: set[str] = set()

        async with get_user_lock(user_id):
            async with get_db_connection() as conn:
                if await is_user_banned(conn, user_id):
                    abort_reason = "banned"
                else:
                    _, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)
                    if not _draft_is_ready(draft):
                        abort_reason = "stale"
                    else:
                        rem = await consume_credit(conn, user_id)
                        if rem is None:
                            abort_reason = "no_credits"
                        else:
                            remaining = rem
                            used_images = await get_user_used_images(conn, user_id)
                            await reset_wizard(conn, user_id, ui_message_id=None)

            # All network calls run strictly OUTSIDE the SQLite transaction
            if abort_reason == "banned":
                return
            if abort_reason == "stale":
                await _send_stale_wizard_notice(bot, chat_id, user_id, source_message=event.message)
                return
            if abort_reason == "no_credits":
                can_ref, ref_bonus = await _user_can_earn_referral(user_id)
                mid = await edit_or_send(
                    bot=bot,
                    chat_id=chat_id,
                    text=build_no_credits_text(TARIFF_PACKS, show_referral=can_ref, referral_bonus=ref_bonus),
                    attachments=[shop_kb(show_referral=can_ref, referral_bonus=ref_bonus)],
                    parse_mode=ParseMode.HTML,
                    source_message=event.message,
                )
                async with get_db_connection() as conn:
                    await reset_wizard(conn, user_id, ui_message_id=mid)
                return

        wait_mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=(
                f"🪄 Сочиняю русскую сказку ({h(draft['child_name'])}) "
                "и верстаю PDF-книжку…\n⏳ Обычно это занимает 15–45 секунд."
            ),
            attachments=[],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )

        llm_t0 = time.monotonic()
        try:
            title, tale_text = await generate_personalized_story(
                client=rt.ai_client,
                model=rt.config.ai.model,
                age_group=draft["age_group"],
                child_name=draft["child_name"],
                child_gender=draft["child_gender"],
                problem_topic=draft["problem_topic"],
                problem_text=draft["problem_text"],
                extra_detail=draft.get("extra_detail"),
            )
            if not tale_text or not tale_text.strip():
                raise ValueError("Empty story text returned")
            llm_sec = time.monotonic() - llm_t0
        except Exception:
            logger.exception("DeepSeek generation failed for user %s", user_id)
            async with get_db_connection() as conn:
                await refund_credit(conn, user_id)
            mid = await edit_or_send(
                bot=bot,
                chat_id=chat_id,
                text="😔 Не удалось сгенерировать сказку из-за сбоя сервиса. Сказка возвращена на ваш баланс!",
                attachments=[_menu_kb()],
                source_message=event.message,
                message_id=wait_mid,
            )
            async with get_db_connection() as conn:
                await save_ui_message_id(conn, user_id, mid)
            return

        image_path = pick_illustration(draft["problem_topic"], exclude_filenames=used_images)
        image_filename = image_path.name if image_path else None

        async with get_db_connection() as conn:
            tale_id = await save_generated_tale(
                conn=conn,
                max_user_id=user_id,
                age_group=draft["age_group"],
                child_name=draft["child_name"],
                child_gender=draft["child_gender"],
                problem_topic=draft["problem_topic"],
                problem_text=draft["problem_text"],
                extra_detail=draft.get("extra_detail"),
                title=title,
                tale_text=tale_text,
                image_filename=image_filename,
            )

        delivered_text = False
        try:
            await delete_msg_safe(bot, event.message or wait_mid, chat_id=chat_id)

            if image_path:
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"✨ <b>{h(title)}</b>\n<i>Персональная сказка ({h(draft['child_name'])})</i>",
                    attachments=[InputMedia(path=str(image_path))],
                    parse_mode=ParseMode.HTML,
                )
            else:
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"✨ <b>{h(title)}</b>",
                    parse_mode=ParseMode.HTML,
                )

            for page in prepare_book(tale_text):
                await bot.send_message(chat_id=chat_id, text=page)
                await asyncio.sleep(0.5)
            delivered_text = True
        except Exception:
            logger.exception("Failed delivering tale text to user %s", user_id)
            if not delivered_text:
                async with get_db_connection() as conn:
                    await delete_generated_tale(conn, tale_id)
                    await refund_credit(conn, user_id)
                mid = await send_fresh_ui(
                    bot=bot,
                    chat_id=chat_id,
                    text="😔 Не удалось отправить сказку из-за сбоя сети. Сказка возвращена на ваш баланс!",
                    attachments=[_menu_kb()],
                    old_message_id=wait_mid,
                )
                async with get_db_connection() as conn:
                    await save_ui_message_id(conn, user_id, mid)
                return

        pdf_sec = 0.0
        pdf_ok = False
        try:
            pdf_sec = await _send_pdf_file_only(
                bot=bot,
                chat_id=chat_id,
                title=title,
                tale_text=tale_text,
                child_name=draft["child_name"],
                image_path=image_path,
                bot_link=rt.config.bot.bot_link,
                caption=f"📄 <b>PDF-книжка «{h(title)}»</b> — удобно сохранить, распечатать или переслать близким.",
            )
            pdf_ok = True
        except Exception:
            logger.exception("Failed building/sending PDF for tale #%s (user %s)", tale_id, user_id)

        reward_info = None
        async with get_db_connection() as conn:
            reward_info = await reward_referrer_if_eligible(
                conn=conn,
                invited_user_id=user_id,
                bonus_tales=rt.config.bot.referral_bonus_tales,
                max_rewards=rt.config.bot.referral_max_rewards,
            )

        if reward_info:
            logger.info(
                "EVENT | referral_rewarded | referrer_id=%s | invited_id=%s | bonus=%s | count=%s/%s",
                reward_info["referrer_id"],
                user_id,
                reward_info["bonus"],
                reward_info["referrals_count"],
                reward_info["max_rewards"],
            )
            await _notify_referrer_bonus(bot, reward_info, user_id)

        is_multi = len(parse_children_names(draft["child_name"])) > 1 or draft["child_gender"] == "group"
        logger.info(
            "EVENT | generation_done | user_id=%s | tale_id=%s | topic=%s | age_group=%s | multi=%s | "
            "llm_sec=%.2f | pdf_sec=%.2f | pdf_ok=%s | remaining=%s",
            user_id,
            tale_id,
            draft["problem_topic"],
            draft["age_group"],
            is_multi,
            llm_sec,
            pdf_sec,
            pdf_ok,
            remaining,
        )

        can_ref, ref_bonus = await _user_can_earn_referral(user_id)
        min_price = get_min_pack_price_rub()
        pack3 = TARIFF_PACKS.get("pack_3")
        pack3_hint = f" ({pack3.title} — {pack3.amount_rub} ₽)" if pack3 else ""
        pdf_note = "" if pdf_ok else "\n⚠️ <i>PDF-книжка не успела загрузиться — нажмите «📄 Скачать PDF» ниже.</i>\n"

        if remaining > 0:
            panel_text = (
                f"✅ Сказка сохранена в разделе «📚 Мои сказки».{pdf_note}\n"
                f"Осталось на балансе: <b>{format_balance_word(remaining)}</b>."
            )
        else:
            ref_pitch = (
                f" или получите <b>+{format_balance_word(ref_bonus)} бесплатно</b> за приглашённого друга."
                if can_ref and ref_bonus > 0
                else "."
            )
            panel_text = (
                f"✅ Сказка сохранена в разделе «📚 Мои сказки».{pdf_note}\n"
                "Бесплатные сказки закончились (баланс: <b>0</b>).\n\n"
                f"💎 Пополните баланс от <b>{min_price} ₽</b>{pack3_hint}{ref_pitch}"
            )

        panel_mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=panel_text,
            attachments=[
                after_tale_kb(
                    tale_id,
                    remaining=remaining,
                    show_referral=can_ref,
                    referral_bonus=ref_bonus,
                    min_price_rub=min_price,
                )
            ],
            parse_mode=ParseMode.HTML,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, panel_mid)
    finally:
        _BUSY_GENERATING.discard(user_id)


# ---------- Библиотека пользователя («Мои сказки» с пагинацией) ----------

async def _show_tales_page(event: MessageCallback, page: int) -> None:
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return
        total = await count_user_tales(conn, user_id)
        total_pages = max(1, math.ceil(total / TALES_PER_PAGE))
        safe_page = max(0, min(page, total_pages - 1))
        tales = await list_user_tales(
            conn,
            user_id,
            limit=TALES_PER_PAGE,
            offset=safe_page * TALES_PER_PAGE,
        )

    if not tales:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="📚 У вас пока нет сохранённых сказок. Нажмите «✨ Создать сказку», чтобы написать первую!",
            attachments=[_menu_kb()],
            source_message=event.message,
        )
    else:
        page_suffix = f" (стр. {safe_page + 1} из {total_pages})" if total_pages > 1 else ""
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=f"📚 <b>Ваши сказки{page_suffix}:</b>\nВыберите любую, чтобы перечитать или скачать PDF.",
            attachments=[tales_list_kb(tales, page=safe_page, total_pages=total_pages)],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )

    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


@user_router.message_callback(F.callback.payload == "tales:list")
async def cb_tales_list(event: MessageCallback):
    chat_id, _, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    await _show_tales_page(event, page=0)


@user_router.message_callback(F.callback.payload.startswith("tales:list:"))
async def cb_tales_list_page(event: MessageCallback):
    chat_id, _, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    parts = event.callback.payload.split(":", 2)
    page = safe_parse_int(parts[2] if len(parts) == 3 else None)
    await _show_tales_page(event, page=page if page is not None else 0)


@user_router.message_callback(F.callback.payload.startswith("tales:open:"))
async def cb_tale_open(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    parts = event.callback.payload.split(":", 2)
    tale_id = safe_parse_int(parts[2] if len(parts) == 3 else None)
    if tale_id is None:
        return
    bot = get_bot(event)

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return
        tale = await get_user_tale(conn, user_id, tale_id)

    if not tale:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="Сказка не найдена.",
            attachments=[_menu_kb()],
            source_message=event.message,
        )
    else:
        text = (
            f"📖 <b>{h(tale['title'])}</b>\n"
            f"Для кого: <b>{h(tale['child_name'])}</b>\n"
            f"Ситуация: <i>{h(tale['problem_text'])}</i>"
        )
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=text,
            attachments=[single_tale_kb(tale_id)],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )

    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


@user_router.message_callback(F.callback.payload.startswith("tales:text:"))
async def cb_tale_text(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    if is_debounced("tales:text", user_id, window_sec=2.0):
        await event.answer(notification="📖 Отправляем текст сказки...")
        return
    await event.answer()
    parts = event.callback.payload.split(":", 2)
    tale_id = safe_parse_int(parts[2] if len(parts) == 3 else None)
    if tale_id is None:
        return
    bot = get_bot(event)

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return
        tale = await get_user_tale(conn, user_id, tale_id)
    if not tale:
        return

    await delete_msg_safe(bot, event.message, chat_id=chat_id)
    await bot.send_message(
        chat_id=chat_id,
        text=f"✨ <b>{h(tale['title'])}</b>",
        parse_mode=ParseMode.HTML,
    )
    for page in prepare_book(tale["tale_text"]):
        await bot.send_message(chat_id=chat_id, text=page)
        await asyncio.sleep(0.5)

    panel_mid = await send_fresh_ui(
        bot=bot,
        chat_id=chat_id,
        text=f"📖 <b>{h(tale['title'])}</b> — выберите действие:",
        attachments=[single_tale_kb(tale_id)],
        parse_mode=ParseMode.HTML,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, panel_mid)


@user_router.message_callback(F.callback.payload.startswith("tales:pdf:"))
async def cb_tale_pdf(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    if user_id in _BUSY_PDF or is_debounced("tales:pdf", user_id, window_sec=2.0):
        await event.answer(notification="📄 PDF уже собирается...")
        return

    parts = event.callback.payload.split(":", 2)
    tale_id = safe_parse_int(parts[2] if len(parts) == 3 else None)
    if tale_id is None:
        await event.answer(notification="Некорректный ID сказки")
        return

    await event.answer(notification="📄 Собираю PDF...")
    bot = get_bot(event)
    rt = get_runtime()

    _BUSY_PDF.add(user_id)
    try:
        async with get_db_connection() as conn:
            if await is_user_banned(conn, user_id):
                return
            tale = await get_user_tale(conn, user_id, tale_id)
        if not tale:
            return

        wait_mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="📄 Собираю PDF-книжку…",
            attachments=[],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )

        img = resolve_illustration(tale.get("image_filename"), tale["problem_topic"])
        try:
            await delete_msg_safe(bot, event.message or wait_mid, chat_id=chat_id)
            await _send_pdf_file_only(
                bot=bot,
                chat_id=chat_id,
                title=tale["title"],
                tale_text=tale["tale_text"],
                child_name=tale["child_name"],
                image_path=img,
                bot_link=rt.config.bot.bot_link,
                caption=f"📄 <b>PDF-книжка «{h(tale['title'])}»</b>",
            )
            panel_text = f"📖 <b>{h(tale['title'])}</b> — выберите действие:"
        except Exception:
            logger.exception("Failed re-sending PDF for tale #%s (user %s)", tale_id, user_id)
            panel_text = f"⚠️ Не удалось отправить PDF для «{h(tale['title'])}». Попробуйте чуть позже:"

        panel_mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=panel_text,
            attachments=[single_tale_kb(tale_id)],
            parse_mode=ParseMode.HTML,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, panel_mid)
    finally:
        _BUSY_PDF.discard(user_id)


# ---------- Обработка текстовых и нетекстовых ответов (только личные чаты) ----------

@user_router.message_created()
async def handle_incoming_message(event: MessageCreated):
    chat_id, user_id, first_name = extract_context(event)
    if not is_private_chat(event, chat_id):
        return

    body = getattr(getattr(event, "message", None), "body", None)
    raw_text = getattr(body, "text", None)
    text = raw_text.strip() if isinstance(raw_text, str) else ""

    if text.startswith("/"):
        cmd_token = text.split(maxsplit=1)[0].split("@", 1)[0].lower()
        if cmd_token in KNOWN_COMMANDS:
            return

    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        user_row, _ = await ensure_user(
            conn,
            user_id,
            first_name,
            rt.config.bot.free_tales_on_start,
            chat_id=chat_id,
        )
        if user_row["is_banned"]:
            return
        state, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)

    old_mid = draft.get("ui_message_id")

    if not text:
        if state == STATE_WAIT_RECEIPT_EMAIL:
            kb_hint = email_input_kb()
            hint = "⚠️ Пожалуйста, отправьте ваш <b>email текстом</b> (например: <i>name@mail.ru</i>)."
        elif state == STATE_WAIT_NAME:
            kb_hint = name_input_kb()
            hint = "⚠️ Пожалуйста, напишите <b>имя ребёнка текстом</b>."
        elif state == STATE_WAIT_CUSTOM_PROBLEM:
            kb_hint = custom_problem_kb()
            hint = "⚠️ Пожалуйста, опишите <b>ситуацию текстом</b>."
        elif state == STATE_WAIT_EXTRA:
            kb_hint = extra_detail_kb()
            hint = "⚠️ Пожалуйста, напишите деталь <b>текстом</b> или нажмите «Пропустить»."
        else:
            kb_hint = _menu_kb()
            hint = FREE_TEXT_HINT

        new_mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=hint,
            attachments=[kb_hint],
            parse_mode=ParseMode.HTML,
            old_message_id=old_mid,
        )
        async with get_db_connection() as conn:
            draft["ui_message_id"] = new_mid
            await set_session(conn, user_id, state, draft)
        return

    if state == STATE_WAIT_RECEIPT_EMAIL:
        await submit_receipt_email_and_create_invoice(
            bot=bot,
            chat_id=chat_id,
            user_id=user_id,
            raw_email=text,
        )
        return

    if state == STATE_WAIT_NAME:
        if not _draft_has_gender(draft):
            await _send_stale_wizard_notice(bot, chat_id, user_id, old_mid=old_mid)
            return
        if len(text) > MAX_NAME_RAW_LEN or len(h(text)) > MAX_NAME_ESCAPED_LEN or not is_valid_child_name(text):
            new_mid = await send_fresh_ui(
                bot=bot,
                chat_id=chat_id,
                text="⚠️ Пожалуйста, напишите имя ребёнка буквами (от 2 до 60 символов, например: <i>Маша</i> или <i>Аня и Ярик</i>):",
                attachments=[name_input_kb()],
                parse_mode=ParseMode.HTML,
                old_message_id=old_mid,
            )
            async with get_db_connection() as conn:
                draft["ui_message_id"] = new_mid
                await set_session(conn, user_id, STATE_WAIT_NAME, draft)
            return

        _drop_keys(draft, "problem_topic", "problem_text", "extra_detail")
        draft["child_name"] = text
        new_mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=(
                f"3️⃣ <b>Шаг 3 из 4.</b> О какой ситуации написать сказку ({h(text)})?\n"
                "Выберите из частых тем или нажмите «Своя ситуация»:"
            ),
            attachments=[problem_kb()],
            parse_mode=ParseMode.HTML,
            old_message_id=old_mid,
        )
        async with get_db_connection() as conn:
            draft["ui_message_id"] = new_mid
            await set_session(conn, user_id, None, draft)
        return

    if state == STATE_WAIT_CUSTOM_PROBLEM:
        if not _draft_has_name(draft) or draft.get("problem_topic") != "magic":
            await _send_stale_wizard_notice(bot, chat_id, user_id, old_mid=old_mid)
            return
        if len(text) < 4 or len(text) > 300 or len(h(text)) > MAX_PROBLEM_ESCAPED_LEN:
            new_mid = await send_fresh_ui(
                bot=bot,
                chat_id=chat_id,
                text="⚠️ Опишите ситуацию коротко — от 4 до 300 символов:",
                attachments=[custom_problem_kb()],
                old_message_id=old_mid,
            )
            async with get_db_connection() as conn:
                draft["ui_message_id"] = new_mid
                await set_session(conn, user_id, STATE_WAIT_CUSTOM_PROBLEM, draft)
            return

        _drop_keys(draft, "extra_detail")
        draft["problem_text"] = text
        new_mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=_extra_prompt_text(),
            attachments=[extra_detail_kb()],
            parse_mode=ParseMode.HTML,
            old_message_id=old_mid,
        )
        async with get_db_connection() as conn:
            draft["ui_message_id"] = new_mid
            await set_session(conn, user_id, STATE_WAIT_EXTRA, draft)
        return

    if state == STATE_WAIT_EXTRA:
        if not _draft_is_ready(draft):
            await _send_stale_wizard_notice(bot, chat_id, user_id, old_mid=old_mid)
            return
        clipped = text[:150]
        while len(h(clipped)) > MAX_EXTRA_ESCAPED_LEN and clipped:
            clipped = clipped[:-1]
        draft["extra_detail"] = clipped
        new_mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=_summary_text(draft),
            attachments=[confirm_wizard_kb()],
            parse_mode=ParseMode.HTML,
            old_message_id=old_mid,
        )
        async with get_db_connection() as conn:
            draft["ui_message_id"] = new_mid
            await set_session(conn, user_id, None, draft)
        return

    new_mid = await send_fresh_ui(
        bot=bot,
        chat_id=chat_id,
        text=FREE_TEXT_HINT,
        attachments=[_menu_kb()],
        parse_mode=ParseMode.HTML,
        old_message_id=old_mid,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, new_mid)
