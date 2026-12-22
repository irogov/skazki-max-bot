import asyncio
import logging
import shutil
import time
from pathlib import Path

from maxapi import F, Router
from maxapi.enums.parse_mode import ParseMode
from maxapi.types import BotStarted, Command, InputMedia, MessageCallback, MessageCreated

from app.runtime import get_runtime
from database.connection import get_db_connection
from database.crud import (
    consume_credit,
    ensure_user,
    get_session,
    get_ui_message_id,
    get_user_credits,
    get_user_tale,
    list_user_tales,
    refund_credit,
    reset_wizard,
    save_generated_tale,
    save_ui_message_id,
    set_session,
    set_user_receipt_email,
)
from handlers.helpers import (
    delete_msg_safe,
    edit_or_send,
    extract_context,
    get_bot,
    send_fresh_ui,
)
from handlers.payments import (
    STATE_WAIT_RECEIPT_EMAIL,
    create_and_show_yookassa_invoice,
    is_valid_email,
)
from keyboards.kb import (
    email_input_kb,
    after_tale_kb,
    age_kb,
    cancel_kb,
    confirm_wizard_kb,
    extra_detail_kb,
    gender_kb,
    main_menu_kb,
    problem_kb,
    shop_kb,
    single_tale_kb,
    tales_list_kb,
)
from lexicon.lexicon import (
    HELP_TEXT,
    NO_CREDITS_TEXT,
    WELCOME_BACK,
    WELCOME_NEW,
    format_balance_word,
)
from services.assets_manager import pick_illustration, resolve_illustration
from services.fairytale import generate_personalized_story, prepare_book
from services.fairytale_properties import AGE_GROUPS, PROBLEM_TOPICS
from services.payment_service import TARIFF_PACKS
from services.pdf_builder import build_tale_pdf

logger = logging.getLogger(__name__)
user_router = Router()

STATE_WAIT_NAME = "wait_child_name"
STATE_WAIT_CUSTOM_PROBLEM = "wait_custom_problem"
STATE_WAIT_EXTRA = "wait_extra_detail"
_START_LOCKS: dict[int, asyncio.Lock] = {}
_LAST_START_TS: dict[int, float] = {}
START_DEBOUNCE_SEC = 5.0


def _summary_text(draft: dict) -> str:
    age_label = AGE_GROUPS[draft["age_group"]]["label"]
    gender_label = "мальчик" if draft["child_gender"] == "boy" else "девочка"
    extra = draft.get("extra_detail") or "не указано"
    return (
        "📋 <b>Проверьте данные для сказки:</b>\n\n"
        f"• <b>Возраст:</b> {age_label}\n"
        f"• <b>Для кого:</b> {draft['child_name']} ({gender_label})\n"
        f"• <b>Ситуация:</b> {draft['problem_text']}\n"
        f"• <b>Любимая деталь:</b> {extra}\n\n"
        "Всё верно? Запускаем волшебство!"
    )


async def _render_home(
    bot,
    chat_id: int,
    user_id: int,
    first_name: str | None,
    source_message=None,
):
    rt = get_runtime()
    async with get_db_connection() as conn:
        user_row, is_new = await ensure_user(
            conn, user_id, first_name, rt.config.bot.free_tales_on_start
        )
        old_mid = await get_ui_message_id(conn, user_id)

    credits_text = format_balance_word(user_row["credits"])
    text = (WELCOME_NEW if is_new else WELCOME_BACK).format(credits_text=credits_text)

    if source_message is not None:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=text,
            attachments=[main_menu_kb()],
            parse_mode=ParseMode.HTML,
            source_message=source_message,
        )
    else:
        mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=text,
            attachments=[main_menu_kb()],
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
) -> None:
    """Sends the PDF booklet as immutable content (no inline keyboard attached)."""
    pdf_path = await asyncio.to_thread(
        build_tale_pdf,
        title=title,
        tale_text=tale_text,
        child_name=child_name,
        image_path=image_path,
        bot_link=bot_link,
    )
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            attachments=[InputMedia(path=str(pdf_path))],
            parse_mode=ParseMode.HTML,
        )
    finally:
        shutil.rmtree(pdf_path.parent, ignore_errors=True)


# ---------- Вход и команды ----------

async def _handle_start_dedup(event) -> None:
    chat_id, user_id, first_name = extract_context(event)
    lock = _START_LOCKS.setdefault(user_id, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        if now - _LAST_START_TS.get(user_id, 0.0) < START_DEBOUNCE_SEC:
            logger.info("Skipped duplicate start event for user %s", user_id)
            return
        _LAST_START_TS[user_id] = now
        await _render_home(get_bot(event), chat_id, user_id, first_name, source_message=None)


@user_router.bot_started()
async def on_bot_started(event: BotStarted):
    await _handle_start_dedup(event)


@user_router.message_created(Command("start"))
async def cmd_start(event: MessageCreated):
    await _handle_start_dedup(event)


@user_router.message_created(Command("help"))
async def cmd_help(event: MessageCreated):
    chat_id, user_id, first_name = extract_context(event)
    bot = get_bot(event)
    rt = get_runtime()
    async with get_db_connection() as conn:
        await ensure_user(conn, user_id, first_name, rt.config.bot.free_tales_on_start)
        old_mid = await get_ui_message_id(conn, user_id)

    mid = await send_fresh_ui(
        bot=bot,
        chat_id=chat_id,
        text=HELP_TEXT,
        attachments=[main_menu_kb()],
        parse_mode=ParseMode.HTML,
        old_message_id=old_mid,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


@user_router.message_callback(F.callback.payload == "menu:home")
async def cb_home(event: MessageCallback):
    await event.answer()
    chat_id, user_id, first_name = extract_context(event)
    await _render_home(
        get_bot(event),
        chat_id,
        user_id,
        first_name,
        source_message=event.message,
    )


@user_router.message_callback(F.callback.payload == "menu:help")
async def cb_help(event: MessageCallback):
    await event.answer()
    chat_id, user_id, _ = extract_context(event)
    mid = await edit_or_send(
        bot=get_bot(event),
        chat_id=chat_id,
        text=HELP_TEXT,
        attachments=[main_menu_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


# ---------- Пошаговая анкета создания сказки (всё в одном экране) ----------

@user_router.message_callback(F.callback.payload == "wizard:start")
async def wizard_start(event: MessageCallback):
    await event.answer()
    chat_id, user_id, first_name = extract_context(event)
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        await ensure_user(conn, user_id, first_name, rt.config.bot.free_tales_on_start)
        credits = await get_user_credits(conn, user_id)

    if credits <= 0:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=NO_CREDITS_TEXT,
            attachments=[shop_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            await reset_wizard(conn, user_id, ui_message_id=mid)
        return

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


@user_router.message_callback(F.callback.payload.startswith("wizard:age:"))
async def wizard_age(event: MessageCallback):
    await event.answer()
    age_group = int(event.callback.payload.split(":")[2])
    chat_id, user_id, _ = extract_context(event)

    mid = await edit_or_send(
        bot=get_bot(event),
        chat_id=chat_id,
        text="2️⃣ <b>Шаг 2 из 4.</b> Для кого пишем сказку?",
        attachments=[gender_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        _, draft = await get_session(conn, user_id)
        draft["age_group"] = age_group
        if mid:
            draft["ui_message_id"] = mid
        await set_session(conn, user_id, None, draft)


@user_router.message_callback(F.callback.payload.startswith("wizard:gender:"))
async def wizard_gender(event: MessageCallback):
    await event.answer()
    gender = event.callback.payload.split(":")[2]
    chat_id, user_id, _ = extract_context(event)

    mid = await edit_or_send(
        bot=get_bot(event),
        chat_id=chat_id,
        text="✍️ Напишите <b>имя ребёнка</b> (например: <i>Маша</i> или <i>Артёмка</i>):",
        attachments=[cancel_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        _, draft = await get_session(conn, user_id)
        draft["child_gender"] = gender
        if mid:
            draft["ui_message_id"] = mid
        await set_session(conn, user_id, STATE_WAIT_NAME, draft)


@user_router.message_callback(F.callback.payload.startswith("wizard:topic:"))
async def wizard_topic(event: MessageCallback):
    await event.answer()
    topic_code = event.callback.payload.split(":")[2]
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)

    if topic_code == "magic":
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=(
                "✍️ Опишите коротко <b>ситуацию или задачу</b>\n"
                "(например: <i>«не хочет есть кашу»</i>, <i>«боится идти к врачу»</i>):"
            ),
            attachments=[cancel_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            _, draft = await get_session(conn, user_id)
            draft["problem_topic"] = topic_code
            if mid:
                draft["ui_message_id"] = mid
            await set_session(conn, user_id, STATE_WAIT_CUSTOM_PROBLEM, draft)
        return

    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=(
            "4️⃣ <b>Шаг 4 из 4 (по желанию).</b>\n"
            "Напишите имя любимой игрушки, питомца или увлечение ребёнка "
            "(например: <i>«кот Барсик»</i> или <i>«синий трактор»</i>) — мы вплетём это в сюжет!\n\n"
            "Или нажмите «Пропустить»."
        ),
        attachments=[extra_detail_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        _, draft = await get_session(conn, user_id)
        draft["problem_topic"] = topic_code
        draft["problem_text"] = PROBLEM_TOPICS[topic_code]["problem"]
        if mid:
            draft["ui_message_id"] = mid
        await set_session(conn, user_id, STATE_WAIT_EXTRA, draft)


@user_router.message_callback(F.callback.payload == "wizard:extra:skip")
async def wizard_skip_extra(event: MessageCallback):
    await event.answer()
    chat_id, user_id, _ = extract_context(event)

    async with get_db_connection() as conn:
        _, draft = await get_session(conn, user_id)
        draft["extra_detail"] = None

    if not {"age_group", "child_name", "child_gender", "problem_topic", "problem_text"}.issubset(draft):
        mid = await edit_or_send(
            bot=get_bot(event),
            chat_id=chat_id,
            text="⚠️ Анкета устарела. Давайте заполним заново!",
            attachments=[main_menu_kb()],
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            await reset_wizard(conn, user_id, ui_message_id=mid)
        return

    mid = await edit_or_send(
        bot=get_bot(event),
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
    await event.answer(notification="🪄 Пишем сказку...")
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        _, draft = await get_session(conn, user_id)
        if not {"age_group", "child_name", "child_gender", "problem_topic", "problem_text"}.issubset(draft):
            mid = await edit_or_send(
                bot=bot,
                chat_id=chat_id,
                text="⚠️ Анкета устарела. Давайте заполним заново!",
                attachments=[main_menu_kb()],
                source_message=event.message,
            )
            await reset_wizard(conn, user_id, ui_message_id=mid)
            return

        remaining = await consume_credit(conn, user_id)
        if remaining is None:
            mid = await edit_or_send(
                bot=bot,
                chat_id=chat_id,
                text=NO_CREDITS_TEXT,
                attachments=[shop_kb()],
                parse_mode=ParseMode.HTML,
                source_message=event.message,
            )
            await reset_wizard(conn, user_id, ui_message_id=mid)
            return
        await reset_wizard(conn, user_id, ui_message_id=None)

    # Редактируем экран анкеты на статус генерации и снимаем кнопки (защита от двойного клика)
    wait_mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=(
            f"🪄 Сочиняю русскую сказку для <b>{draft['child_name']}</b> "
            "и верстаю PDF-книжку…\n⏳ Обычно это занимает 15–30 секунд."
        ),
        attachments=[],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )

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
    except Exception:
        logger.exception("DeepSeek generation failed for user %s", user_id)
        async with get_db_connection() as conn:
            await refund_credit(conn, user_id)
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="😔 Не удалось сгенерировать сказку из-за сбоя сервиса. Сказка возвращена на ваш баланс!",
            attachments=[main_menu_kb()],
            source_message=event.message,
            message_id=wait_mid,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, mid)
        return

    image_path = pick_illustration(draft["problem_topic"])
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

    # Убираем временное сообщение ожидания перед выдачей готовой сказки
    await delete_msg_safe(bot, event.message or wait_mid, chat_id=chat_id)

    # 1) Неизменяемый контент: обложка + заголовок
    if image_path:
        await bot.send_message(
            chat_id=chat_id,
            text=f"✨ <b>{title}</b>\n<i>Персональная сказка для {draft['child_name']}</i>",
            attachments=[InputMedia(path=str(image_path))],
            parse_mode=ParseMode.HTML,
        )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=f"✨ <b>{title}</b>",
            parse_mode=ParseMode.HTML,
        )

    # 2) Неизменяемый контент: текст сказки
    for page in prepare_book(tale_text):
        await bot.send_message(chat_id=chat_id, text=page)
        await asyncio.sleep(0.5)

    # 3) Неизменяемый контент: PDF-книжка (без кнопок, чтобы навигация никогда её не затёрла)
    await _send_pdf_file_only(
        bot=bot,
        chat_id=chat_id,
        title=title,
        tale_text=tale_text,
        child_name=draft["child_name"],
        image_path=image_path,
        bot_link=rt.config.bot.bot_link,
        caption=f"📄 <b>PDF-книжка «{title}»</b> — удобно сохранить, распечатать или переслать близким.",
    )

    # 4) Отдельная нижняя панель управления (дальнейшие клики будут редактировать только её)
    panel_text = (
        f"✅ Сказка сохранена в разделе «📚 Мои сказки».\n"
        f"Осталось на балансе: <b>{format_balance_word(remaining)}</b>."
    )
    panel_mid = await send_fresh_ui(
        bot=bot,
        chat_id=chat_id,
        text=panel_text,
        attachments=[after_tale_kb(tale_id)],
        parse_mode=ParseMode.HTML,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, panel_mid)


# ---------- Библиотека пользователя («Мои сказки») ----------

@user_router.message_callback(F.callback.payload == "tales:list")
async def cb_tales_list(event: MessageCallback):
    await event.answer()
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)

    async with get_db_connection() as conn:
        tales = await list_user_tales(conn, user_id, limit=10)

    if not tales:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="📚 У вас пока нет сохранённых сказок. Нажмите «✨ Создать сказку», чтобы написать первую!",
            attachments=[main_menu_kb()],
            source_message=event.message,
        )
    else:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="📚 <b>Ваши последние сказки:</b>\nВыберите любую, чтобы перечитать или скачать PDF.",
            attachments=[tales_list_kb(tales)],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )

    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


@user_router.message_callback(F.callback.payload.startswith("tales:open:"))
async def cb_tale_open(event: MessageCallback):
    await event.answer()
    tale_id = int(event.callback.payload.split(":")[2])
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)

    async with get_db_connection() as conn:
        tale = await get_user_tale(conn, user_id, tale_id)

    if not tale:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="Сказка не найдена.",
            attachments=[main_menu_kb()],
            source_message=event.message,
        )
    else:
        text = (
            f"📖 <b>{tale['title']}</b>\n"
            f"Для кого: <b>{tale['child_name']}</b>\n"
            f"Ситуация: <i>{tale['problem_text']}</i>"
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
    await event.answer()
    tale_id = int(event.callback.payload.split(":")[2])
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)

    async with get_db_connection() as conn:
        tale = await get_user_tale(conn, user_id, tale_id)
    if not tale:
        return

    # Удаляем верхнюю карточку, отдаём текст, а снизу показываем свежую панель управления
    await delete_msg_safe(bot, event.message, chat_id=chat_id)
    await bot.send_message(
        chat_id=chat_id,
        text=f"✨ <b>{tale['title']}</b>",
        parse_mode=ParseMode.HTML,
    )
    for page in prepare_book(tale["tale_text"]):
        await bot.send_message(chat_id=chat_id, text=page)
        await asyncio.sleep(0.5)

    panel_mid = await send_fresh_ui(
        bot=bot,
        chat_id=chat_id,
        text=f"📖 <b>{tale['title']}</b> — выберите действие:",
        attachments=[single_tale_kb(tale_id)],
        parse_mode=ParseMode.HTML,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, panel_mid)


@user_router.message_callback(F.callback.payload.startswith("tales:pdf:"))
async def cb_tale_pdf(event: MessageCallback):
    await event.answer(notification="📄 Собираю PDF...")
    tale_id = int(event.callback.payload.split(":")[2])
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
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
    await delete_msg_safe(bot, event.message or wait_mid, chat_id=chat_id)
    await _send_pdf_file_only(
        bot=bot,
        chat_id=chat_id,
        title=tale["title"],
        tale_text=tale["tale_text"],
        child_name=tale["child_name"],
        image_path=img,
        bot_link=rt.config.bot.bot_link,
        caption=f"📄 <b>PDF-книжка «{tale['title']}»</b>",
    )

    panel_mid = await send_fresh_ui(
        bot=bot,
        chat_id=chat_id,
        text=f"📖 <b>{tale['title']}</b> — выберите действие:",
        attachments=[single_tale_kb(tale_id)],
        parse_mode=ParseMode.HTML,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, panel_mid)


# ---------- Обработка текстовых ответов на шагах анкеты (удаляем старый вопрос) ----------

@user_router.message_created(F.message.body.text)
async def handle_text_input(event: MessageCreated):
    text = (event.message.body.text or "").strip()
    if not text or text.startswith("/"):
        return

    chat_id, user_id, first_name = extract_context(event)
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        await ensure_user(conn, user_id, first_name, rt.config.bot.free_tales_on_start)
        state, draft = await get_session(conn, user_id)

    old_mid = draft.get("ui_message_id")

    if state == STATE_WAIT_RECEIPT_EMAIL:
        if not is_valid_email(text):
            new_mid = await send_fresh_ui(
                bot=bot,
                chat_id=chat_id,
                text="⚠️ Похоже, это некорректный email. Введите адрес вида <i>name@mail.ru</i>:",
                attachments=[email_input_kb()],
                parse_mode=ParseMode.HTML,
                old_message_id=old_mid,
            )
            async with get_db_connection() as conn:
                draft["ui_message_id"] = new_mid
                await set_session(conn, user_id, STATE_WAIT_RECEIPT_EMAIL, draft)
            return

        pack_code = draft.pop("pending_pack_code", None)
        async with get_db_connection() as conn:
            await set_user_receipt_email(conn, user_id, text)
            await set_session(conn, user_id, None, draft)

        pack = TARIFF_PACKS.get(pack_code or "")
        if pack is None:
            new_mid = await send_fresh_ui(
                bot=bot,
                chat_id=chat_id,
                text="✅ Email сохранён! Выберите пакет сказок:",
                attachments=[shop_kb()],
                old_message_id=old_mid,
            )
            async with get_db_connection() as conn:
                await save_ui_message_id(conn, user_id, new_mid)
            return

        await create_and_show_yookassa_invoice(
            bot=bot,
            chat_id=chat_id,
            user_id=user_id,
            pack=pack,
            customer_email=text,
            old_message_id=old_mid,
        )
        return

    if state == STATE_WAIT_NAME:
        if len(text) > 40:
            new_mid = await send_fresh_ui(
                bot=bot,
                chat_id=chat_id,
                text="⚠️ Имя слишком длинное — напишите, пожалуйста, до 40 символов:",
                attachments=[cancel_kb()],
                old_message_id=old_mid,
            )
            async with get_db_connection() as conn:
                draft["ui_message_id"] = new_mid
                await set_session(conn, user_id, STATE_WAIT_NAME, draft)
            return

        draft["child_name"] = text
        new_mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=(
                f"3️⃣ <b>Шаг 3 из 4.</b> О какой ситуации написать сказку для <b>{text}</b>?\n"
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
        if len(text) < 4 or len(text) > 300:
            new_mid = await send_fresh_ui(
                bot=bot,
                chat_id=chat_id,
                text="⚠️ Опишите ситуацию коротко — от 4 до 300 символов:",
                attachments=[cancel_kb()],
                old_message_id=old_mid,
            )
            async with get_db_connection() as conn:
                draft["ui_message_id"] = new_mid
                await set_session(conn, user_id, STATE_WAIT_CUSTOM_PROBLEM, draft)
            return

        draft["problem_text"] = text
        new_mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=(
                "4️⃣ <b>Шаг 4 из 4 (по желанию).</b>\n"
                "Напишите имя любимой игрушки, питомца или увлечение ребёнка "
                "— или нажмите «Пропустить»."
            ),
            attachments=[extra_detail_kb()],
            parse_mode=ParseMode.HTML,
            old_message_id=old_mid,
        )
        async with get_db_connection() as conn:
            draft["ui_message_id"] = new_mid
            await set_session(conn, user_id, STATE_WAIT_EXTRA, draft)
        return

    if state == STATE_WAIT_EXTRA:
        draft["extra_detail"] = text[:150]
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

    # Сообщение вне анкеты: удаляем старое меню и показываем актуальное внизу
    new_mid = await send_fresh_ui(
        bot=bot,
        chat_id=chat_id,
        text="Используйте кнопки меню ниже, чтобы создать сказку или открыть сохранённые 👇",
        attachments=[main_menu_kb()],
        old_message_id=old_mid,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, new_mid)
