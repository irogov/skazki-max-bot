import logging

from maxapi import F, Router
from maxapi.enums.parse_mode import ParseMode
from maxapi.types import MessageCallback

from app.runtime import get_runtime
from database.connection import get_db_connection
from database.crud import (
    complete_payment_and_add_credits,
    create_payment_record,
    ensure_user,
    get_payment_record,
    get_user_credits,
    save_ui_message_id,
    update_payment_external_id,
)
from handlers.helpers import edit_or_send, extract_context, get_bot
from keyboards.kb import main_menu_kb, shop_kb, stub_payment_kb, yookassa_payment_kb
from lexicon.lexicon import format_balance_word
from services.payment_service import TARIFF_PACKS

logger = logging.getLogger(__name__)
payment_router = Router()


@payment_router.message_callback(F.callback.payload == "shop:open")
async def open_shop(event: MessageCallback):
    await event.answer()
    chat_id, user_id, first_name = extract_context(event)
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        await ensure_user(conn, user_id, first_name, rt.config.bot.free_tales_on_start)
        credits = await get_user_credits(conn, user_id)

    mode_note = (
        "\n\n🧪 <i>Включён тестовый режим оплаты (заглушка): деньги не списываются.</i>"
        if rt.payment_service.is_stub
        else ""
    )
    text = (
        f"💎 <b>Пополнение баланса сказок</b>\n\n"
        f"Сейчас на счёте: <b>{format_balance_word(credits)}</b>.\n"
        f"Выберите подходящий пакет:{mode_note}"
    )
    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=text,
        attachments=[shop_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


@payment_router.message_callback(F.callback.payload.startswith("shop:buy:"))
async def start_purchase(event: MessageCallback):
    await event.answer()
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)
    pack_code = event.callback.payload.split(":", 2)[2]
    pack = TARIFF_PACKS.get(pack_code)
    if not pack:
        return

    rt = get_runtime()
    if rt.payment_service.is_stub:
        async with get_db_connection() as conn:
            payment_id = await create_payment_record(
                conn=conn,
                max_user_id=user_id,
                pack_code=pack.code,
                tales_count=pack.tales_count,
                amount_rub=pack.amount_rub,
                provider="stub",
            )
        text = (
            f"🧪 <b>Тестовый заказ #{payment_id}</b>\n\n"
            f"Пакет: <b>{pack.title}</b>\n"
            f"Сумма: <b>{pack.amount_rub} ₽</b>\n\n"
            "Нажмите кнопку ниже, чтобы имитировать успешную оплату и начислить сказки."
        )
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=text,
            attachments=[stub_payment_kb(payment_id)],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, mid)
        return

    try:
        async with get_db_connection() as conn:
            payment_id = await create_payment_record(
                conn=conn,
                max_user_id=user_id,
                pack_code=pack.code,
                tales_count=pack.tales_count,
                amount_rub=pack.amount_rub,
                provider="yookassa",
            )
        ext_id, pay_url = await rt.payment_service.create_yookassa_payment(
            pack=pack,
            max_user_id=user_id,
            local_payment_id=payment_id,
        )
        async with get_db_connection() as conn:
            await update_payment_external_id(conn, payment_id, ext_id)
    except Exception:
        logger.exception("Failed to create YooKassa payment")
        await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="⚠️ Не удалось создать платёж. Попробуйте чуть позже.",
            attachments=[shop_kb()],
            source_message=event.message,
        )
        return

    text = (
        f"💳 <b>Заказ #{payment_id}</b>\n\n"
        f"Пакет: <b>{pack.title}</b> — <b>{pack.amount_rub} ₽</b>\n\n"
        "1. Нажмите «💳 Перейти к оплате».\n"
        "2. После оплаты вернитесь сюда и нажмите «🔄 Я оплатил — проверить»."
    )
    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=text,
        attachments=[yookassa_payment_kb(payment_id, pay_url)],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


@payment_router.message_callback(F.callback.payload.startswith("pay:stub_confirm:"))
async def confirm_stub_payment(event: MessageCallback):
    rt = get_runtime()
    if not rt.payment_service.is_stub:
        await event.answer(notification="Тестовый режим отключён")
        return

    payment_id = int(event.callback.payload.split(":", 2)[2])
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)

    async with get_db_connection() as conn:
        credited, added, new_balance = await complete_payment_and_add_credits(
            conn=conn,
            payment_id=payment_id,
            max_user_id=user_id,
        )

    if credited:
        await event.answer(notification="✅ Тестовая оплата прошла!")
        text = (
            f"🎉 <b>Оплата прошла успешно (тест)!</b>\n\n"
            f"Начислено: <b>+{format_balance_word(added)}</b>\n"
            f"Текущий баланс: <b>{format_balance_word(new_balance)}</b>"
        )
    else:
        await event.answer(notification="Этот заказ уже был зачислен")
        text = f"ℹ️ Заказ #{payment_id} уже оплачен. Баланс: <b>{format_balance_word(new_balance)}</b>."

    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=text,
        attachments=[main_menu_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


@payment_router.message_callback(F.callback.payload.startswith("pay:check:"))
async def check_yookassa_payment(event: MessageCallback):
    payment_id = int(event.callback.payload.split(":", 2)[2])
    chat_id, user_id, _ = extract_context(event)
    bot = get_bot(event)
    rt = get_runtime()

    async with get_db_connection() as conn:
        record = await get_payment_record(conn, payment_id, user_id)

    if not record or not record.get("external_id"):
        await event.answer(notification="Платёж не найден")
        return

    try:
        status = await rt.payment_service.get_yookassa_status(record["external_id"])
    except Exception:
        logger.exception("YooKassa status check failed")
        await event.answer(notification="Ошибка связи с ЮKassa, повторите позже")
        return

    if status == "succeeded":
        async with get_db_connection() as conn:
            credited, added, new_balance = await complete_payment_and_add_credits(
                conn=conn,
                payment_id=payment_id,
                max_user_id=user_id,
            )
        await event.answer(notification="✅ Оплата подтверждена!")
        msg = (
            f"🎉 <b>Оплата подтверждена!</b>\n"
            f"Начислено: <b>+{format_balance_word(added)}</b>\n"
            f"Текущий баланс: <b>{format_balance_word(new_balance)}</b>"
            if credited
            else f"ℹ️ Заказ уже зачислен. Ваш баланс: <b>{format_balance_word(new_balance)}</b>."
        )
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=msg,
            attachments=[main_menu_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, mid)
    elif status == "canceled":
        await event.answer(notification="Платёж отменён")
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="❌ Платёж был отменён. Вы можете выбрать пакет заново.",
            attachments=[shop_kb()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, mid)
    else:
        await event.answer(notification="Оплата ещё не поступила — попробуйте через 10 секунд")
