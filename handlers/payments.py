import asyncio
import logging

from maxapi import F, Router
from maxapi.enums.parse_mode import ParseMode
from maxapi.types import MessageCallback

from app.runtime import get_runtime
from config.config import is_safe_public_url, is_valid_email
from database.connection import get_db_connection
from database.crud import (
    complete_payment_and_add_credits,
    create_payment_record,
    ensure_user,
    find_recent_pending_payment_for_pack,
    get_payment_record,
    get_referral_stats,
    get_session,
    get_ui_message_id,
    get_user_credits,
    get_user_receipt_email,
    is_user_banned,
    list_recent_pending_yookassa_payments,
    save_ui_message_id,
    set_session,
    set_user_receipt_email,
    update_payment_external_details,
    update_payment_status,
)
from handlers.helpers import (
    edit_or_send,
    extract_context,
    get_bot,
    get_user_lock,
    h,
    is_debounced,
    is_private_chat,
    safe_parse_int,
    send_fresh_ui,
)
from keyboards.kb import (
    email_input_kb,
    main_menu_kb,
    shop_kb,
    stub_payment_kb,
    yookassa_payment_kb,
)
from lexicon.lexicon import format_balance_word
from services.payment_service import (
    TARIFF_PACKS,
    TariffPack,
    is_valid_external_payment_id,
    verify_yookassa_payment_succeeded,
)

logger = logging.getLogger(__name__)
payment_router = Router()

STATE_WAIT_RECEIPT_EMAIL = "wait_receipt_email"
_BUSY_PAYING: set[int] = set()


def _menu_kb_for_runtime():
    rt = get_runtime()
    return main_menu_kb(show_referral=rt.is_referral_active())


async def _shop_kb_for_user(user_id: int):
    rt = get_runtime()
    if not rt.is_referral_active():
        return shop_kb(show_referral=False, referral_bonus=0)
    async with get_db_connection() as conn:
        stats = await get_referral_stats(conn, user_id, rt.config.bot.referral_bonus_tales)
    can_earn = stats["rewarded_count"] < rt.config.bot.referral_max_rewards
    return shop_kb(show_referral=can_earn, referral_bonus=rt.config.bot.referral_bonus_tales)


def _email_prompt_text(pack: TariffPack, is_change: bool = False) -> str:
    heading = (
        "✉️ <b>Укажите новый email для электронного чека</b>"
        if is_change
        else "🧾 <b>Куда прислать электронный чек?</b>"
    )
    return (
        f"{heading}\n\n"
        "Напишите ваш <b>email</b> (например: <code>name@mail.ru</code>).\n\n"
        "• Почта нужна один раз для официального чека — больше спрашивать не будем и спам не шлём.\n"
        "• Сразу после этого откроется безопасная страница ЮKassa — можно оплатить "
        "<b>через СБП или картой</b>.\n\n"
        f"<i>Выбранный пакет: {h(pack.title)} — {pack.amount_rub} ₽</i>"
    )


def _render_invoice_text(
    payment_id: int,
    pack: TariffPack,
    customer_email: str | None,
    send_receipt: bool,
) -> str:
    receipt_line = (
        f"Чек придёт на: <code>{h(customer_email)}</code>\n\n"
        if send_receipt and customer_email
        else "\n"
    )
    return (
        f"💳 <b>Заказ #{payment_id}</b>\n\n"
        f"Пакет: <b>{h(pack.title)}</b> — <b>{pack.amount_rub} ₽</b>\n"
        f"{receipt_line}"
        "1. Нажмите «💳 Перейти к оплате (СБП / карта)».\n"
        "2. После оплаты сказки зачислятся <b>автоматически</b> в течение 20–30 секунд "
        "(или нажмите «🔄 Я оплатил — проверить»)."
    )


async def _show_invoice_screen(
    bot,
    chat_id: int,
    user_id: int,
    payment_id: int,
    pack: TariffPack,
    pay_url: str,
    customer_email: str | None,
    send_receipt: bool,
    source_message=None,
    old_message_id: str | None = None,
) -> None:
    text = _render_invoice_text(payment_id, pack, customer_email, send_receipt)
    kb = yookassa_payment_kb(payment_id, pay_url, pack.code, show_change_email=send_receipt)
    if source_message is not None:
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=text,
            attachments=[kb],
            parse_mode=ParseMode.HTML,
            source_message=source_message,
        )
    else:
        mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=text,
            attachments=[kb],
            parse_mode=ParseMode.HTML,
            old_message_id=old_message_id,
        )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


async def _notify_auto_credited_payment(
    bot,
    chat_id: int,
    user_id: int,
    added: int,
    new_balance: int,
) -> None:
    if int(chat_id) <= 0:
        return
    try:
        async with get_db_connection() as conn:
            old_mid = await get_ui_message_id(conn, user_id)
        text = (
            "🎉 <b>Оплата подтверждена!</b>\n\n"
            f"Начислено: <b>+{format_balance_word(added)}</b>\n"
            f"Текущий баланс: <b>{format_balance_word(new_balance)}</b>\n\n"
            "Можно сразу создавать новую сказку 👇"
        )
        mid = await send_fresh_ui(
            bot=bot,
            chat_id=chat_id,
            text=text,
            attachments=[_menu_kb_for_runtime()],
            parse_mode=ParseMode.HTML,
            old_message_id=old_mid,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, mid)
    except Exception:
        logger.exception("Failed to send auto-credit notification to user %s", user_id)


async def _evaluate_yookassa_record(
    rec: dict,
    via: str,
) -> tuple[str, int, int]:
    rt = get_runtime()
    ext_id = rec.get("external_id")
    if not is_valid_external_payment_id(ext_id):
        logger.warning("Invalid external_id in DB payment #%s: %r", rec["payment_id"], ext_id)
        return "error", 0, 0

    try:
        yk_data = await rt.payment_service.get_yookassa_payment(ext_id)
    except Exception as e:
        logger.debug("YooKassa check failed for payment #%s (%s): %s", rec["payment_id"], via, e)
        return "error", 0, 0

    status = str(yk_data.get("status", "pending"))
    uid = int(rec["max_user_id"])
    pid = int(rec["payment_id"])

    if status == "succeeded":
        ok, reason = verify_yookassa_payment_succeeded(
            yk_data,
            expected_amount_rub=int(rec["amount_rub"]),
            expected_payment_id=pid,
            expected_user_id=uid,
            expected_pack_code=str(rec["pack_code"]),
        )
        if not ok:
            logger.error(
                "SECURITY | YooKassa verification failed for payment #%s (user=%s, via=%s): %s",
                pid,
                uid,
                via,
                reason,
            )
            async with get_db_connection() as conn:
                await update_payment_status(conn, pid, "mismatch")
            return "mismatch", 0, 0

        async with get_db_connection() as conn:
            credited, added, new_balance = await complete_payment_and_add_credits(
                conn=conn,
                payment_id=pid,
                max_user_id=uid,
            )
        if credited:
            logger.info(
                "EVENT | payment_succeeded | user_id=%s | payment_id=%s | pack=%s | amount=%s | via=%s",
                uid,
                pid,
                rec["pack_code"],
                rec["amount_rub"],
                via,
            )
            return "succeeded", added, new_balance
        return "already_succeeded", 0, new_balance

    if status == "canceled":
        async with get_db_connection() as conn:
            await update_payment_status(conn, pid, "canceled")
        logger.info("EVENT | payment_canceled | user_id=%s | payment_id=%s | via=%s", uid, pid, via)
        return "canceled", 0, 0

    return "pending", 0, 0


async def reconcile_user_pending_payments(
    bot,
    user_id: int,
    chat_id: int | None = None,
    notify: bool = False,
) -> int:
    rt = get_runtime()
    if rt.payment_service.is_stub:
        return 0

    async with get_db_connection() as conn:
        pending = await list_recent_pending_yookassa_payments(
            conn,
            max_age_minutes=rt.config.payment.poll_window_min,
            max_user_id=user_id,
        )

    total_added = 0
    for rec in pending:
        try:
            outcome, added, new_balance = await _evaluate_yookassa_record(rec, via="reconcile")
            if outcome == "succeeded":
                total_added += added
                target_chat = chat_id if (chat_id and chat_id > 0) else rec.get("chat_id")
                if notify and target_chat and int(target_chat) > 0:
                    await _notify_auto_credited_payment(bot, int(target_chat), user_id, added, new_balance)
        except Exception:
            logger.exception("Error reconciling payment #%s for user %s", rec.get("payment_id"), user_id)
    return total_added


async def payment_polling_loop(bot) -> None:
    rt = get_runtime()
    interval = rt.config.payment.poll_interval_sec
    window_min = rt.config.payment.poll_window_min

    while True:
        await asyncio.sleep(interval)
        if rt.payment_service.is_stub:
            continue
        try:
            async with get_db_connection() as conn:
                pending = await list_recent_pending_yookassa_payments(
                    conn,
                    max_age_minutes=window_min,
                )
        except Exception:
            logger.exception("Payment poller DB query failed")
            continue

        for rec in pending:
            try:
                outcome, added, new_balance = await _evaluate_yookassa_record(rec, via="poller")
                if outcome == "succeeded" and rec.get("chat_id") and int(rec["chat_id"]) > 0:
                    await _notify_auto_credited_payment(
                        bot,
                        int(rec["chat_id"]),
                        int(rec["max_user_id"]),
                        added,
                        new_balance,
                    )
            except Exception:
                logger.exception("Payment poller failed processing payment #%s", rec.get("payment_id"))


async def create_and_show_yookassa_invoice(
    bot,
    chat_id: int,
    user_id: int,
    pack: TariffPack,
    customer_email: str | None,
    source_message=None,
    old_message_id: str | None = None,
) -> None:
    rt = get_runtime()
    send_receipt = rt.config.payment.send_receipt
    norm_email = (customer_email or "").strip().lower()

    async with get_db_connection() as conn:
        existing = await find_recent_pending_payment_for_pack(
            conn,
            max_user_id=user_id,
            pack_code=pack.code,
            max_age_minutes=rt.config.payment.poll_window_min,
        )

    if existing and is_valid_external_payment_id(existing.get("external_id")):
        try:
            yk_data = await rt.payment_service.get_yookassa_payment(existing["external_id"])
            live_status = str(yk_data.get("status", "pending"))
        except Exception as e:
            logger.warning("Could not inspect existing pending payment #%s: %s", existing["payment_id"], e)
            yk_data = None
            live_status = "unknown"

        if live_status == "succeeded" and yk_data is not None:
            ok, reason = verify_yookassa_payment_succeeded(
                yk_data,
                expected_amount_rub=int(existing["amount_rub"]),
                expected_payment_id=int(existing["payment_id"]),
                expected_user_id=user_id,
                expected_pack_code=str(existing["pack_code"]),
            )
            if ok:
                async with get_db_connection() as conn:
                    credited, added, new_balance = await complete_payment_and_add_credits(
                        conn,
                        int(existing["payment_id"]),
                        user_id,
                    )
                msg = (
                    f"🎉 <b>Оплата по заказу #{existing['payment_id']} уже подтверждена!</b>\n"
                    f"Начислено: <b>+{format_balance_word(added)}</b>\n"
                    f"Текущий баланс: <b>{format_balance_word(new_balance)}</b>"
                    if credited
                    else f"ℹ️ Заказ #{existing['payment_id']} уже зачислен. Баланс: <b>{format_balance_word(new_balance)}</b>."
                )
                if source_message is not None:
                    mid = await edit_or_send(
                        bot=bot,
                        chat_id=chat_id,
                        text=msg,
                        attachments=[_menu_kb_for_runtime()],
                        parse_mode=ParseMode.HTML,
                        source_message=source_message,
                    )
                else:
                    mid = await send_fresh_ui(
                        bot=bot,
                        chat_id=chat_id,
                        text=msg,
                        attachments=[_menu_kb_for_runtime()],
                        parse_mode=ParseMode.HTML,
                        old_message_id=old_message_id,
                    )
                async with get_db_connection() as conn:
                    await save_ui_message_id(conn, user_id, mid)
                return
            logger.error("SECURITY | Existing payment #%s failed verification: %s", existing["payment_id"], reason)
            async with get_db_connection() as conn:
                await update_payment_status(conn, int(existing["payment_id"]), "mismatch")
        elif live_status == "canceled":
            async with get_db_connection() as conn:
                await update_payment_status(conn, int(existing["payment_id"]), "canceled")
        elif live_status in {"pending", "waiting_for_capture"}:
            existing_email = (existing.get("receipt_email") or "").strip().lower()
            email_matches = (not send_receipt) or (existing_email == norm_email and bool(norm_email))
            if not email_matches:
                async with get_db_connection() as conn:
                    await update_payment_status(conn, int(existing["payment_id"]), "superseded")
                logger.info(
                    "EVENT | payment_superseded_email_change | user_id=%s | old_payment_id=%s",
                    user_id,
                    existing["payment_id"],
                )
            else:
                conf = yk_data.get("confirmation") if isinstance(yk_data, dict) else None
                live_url = str(conf.get("confirmation_url", "")) if isinstance(conf, dict) else ""
                reuse_url = (
                    live_url
                    if is_safe_public_url(live_url, require_https=True)
                    else (existing.get("confirmation_url") or "")
                )
                if is_safe_public_url(reuse_url, require_https=True):
                    logger.info(
                        "EVENT | payment_reused | user_id=%s | payment_id=%s | pack=%s",
                        user_id,
                        existing["payment_id"],
                        pack.code,
                    )
                    await _show_invoice_screen(
                        bot=bot,
                        chat_id=chat_id,
                        user_id=user_id,
                        payment_id=int(existing["payment_id"]),
                        pack=pack,
                        pay_url=reuse_url,
                        customer_email=customer_email,
                        send_receipt=send_receipt,
                        source_message=source_message,
                        old_message_id=old_message_id,
                    )
                    return

    payment_id: int | None = None
    try:
        async with get_db_connection() as conn:
            payment_id = await create_payment_record(
                conn=conn,
                max_user_id=user_id,
                pack_code=pack.code,
                tales_count=pack.tales_count,
                amount_rub=pack.amount_rub,
                provider="yookassa",
                receipt_email=customer_email if send_receipt else None,
            )
        ext_id, pay_url = await rt.payment_service.create_yookassa_payment(
            pack=pack,
            max_user_id=user_id,
            local_payment_id=payment_id,
            customer_email=customer_email,
        )
        async with get_db_connection() as conn:
            await update_payment_external_details(conn, payment_id, ext_id, pay_url)
        logger.info(
            "EVENT | payment_created | user_id=%s | payment_id=%s | pack=%s | amount=%s",
            user_id,
            payment_id,
            pack.code,
            pack.amount_rub,
        )
    except Exception:
        logger.exception("Failed to create YooKassa payment for user %s", user_id)
        if payment_id is not None:
            try:
                async with get_db_connection() as conn:
                    await update_payment_status(conn, payment_id, "failed")
            except Exception:
                logger.exception("Failed to mark payment #%s as failed", payment_id)
        err_text = "⚠️ Не удалось создать платёж. Попробуйте ещё раз через минуту."
        s_kb = await _shop_kb_for_user(user_id)
        if source_message is not None:
            mid = await edit_or_send(
                bot=bot,
                chat_id=chat_id,
                text=err_text,
                attachments=[s_kb],
                source_message=source_message,
            )
        else:
            mid = await send_fresh_ui(
                bot=bot,
                chat_id=chat_id,
                text=err_text,
                attachments=[s_kb],
                old_message_id=old_message_id,
            )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, mid)
        return

    await _show_invoice_screen(
        bot=bot,
        chat_id=chat_id,
        user_id=user_id,
        payment_id=payment_id,
        pack=pack,
        pay_url=pay_url,
        customer_email=customer_email,
        send_receipt=send_receipt,
        source_message=source_message,
        old_message_id=old_message_id,
    )


async def submit_receipt_email_and_create_invoice(
    bot,
    chat_id: int,
    user_id: int,
    raw_email: str,
) -> bool:
    """
    Atomically consumes STATE_WAIT_RECEIPT_EMAIL under per-user lock + _BUSY_PAYING
    without holding the SQLite connection lock across any network I/O.
    """
    if user_id in _BUSY_PAYING:
        return True

    rt = get_runtime()
    _BUSY_PAYING.add(user_id)
    try:
        async with get_user_lock(user_id):
            invalid_email = False
            old_mid: str | None = None
            clean_email = ""
            pack_code: str | None = None
            draft: dict = {}

            async with get_db_connection() as conn:
                if await is_user_banned(conn, user_id):
                    return True
                state, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)
                if state != STATE_WAIT_RECEIPT_EMAIL:
                    return False

                old_mid = draft.get("ui_message_id")
                if not is_valid_email(raw_email):
                    invalid_email = True
                else:
                    clean_email = raw_email.strip()
                    pack_code = draft.pop("pending_pack_code", None)
                    await set_user_receipt_email(conn, user_id, clean_email)
                    await set_session(conn, user_id, None, draft)

            # All network calls happen strictly OUTSIDE the SQLite transaction
            if invalid_email:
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
                return True

            pack = TARIFF_PACKS.get(pack_code or "")
            if pack is None or not rt.payment_service.requires_receipt_email:
                s_kb = await _shop_kb_for_user(user_id)
                new_mid = await send_fresh_ui(
                    bot=bot,
                    chat_id=chat_id,
                    text="✅ Email сохранён! Выберите пакет сказок:",
                    attachments=[s_kb],
                    old_message_id=old_mid,
                )
                async with get_db_connection() as conn:
                    await save_ui_message_id(conn, user_id, new_mid)
                return True

            await create_and_show_yookassa_invoice(
                bot=bot,
                chat_id=chat_id,
                user_id=user_id,
                pack=pack,
                customer_email=clean_email,
                old_message_id=old_mid,
            )
            return True
    finally:
        _BUSY_PAYING.discard(user_id)


@payment_router.message_callback(F.callback.payload == "shop:open")
async def open_shop(event: MessageCallback):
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
        _, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)
        draft.pop("pending_pack_code", None)
        await set_session(conn, user_id, None, draft)

    newly_credited = await reconcile_user_pending_payments(bot, user_id, chat_id=chat_id, notify=False)

    async with get_db_connection() as conn:
        credits = await get_user_credits(conn, user_id)

    logger.info("EVENT | shop_opened | user_id=%s | credits=%s | reconciled=%s", user_id, credits, newly_credited)

    reconcile_note = (
        f"\n✅ Найдена подтверждённая оплата: начислено <b>+{format_balance_word(newly_credited)}</b>!\n"
        if newly_credited > 0
        else ""
    )
    mode_note = (
        "\n\n🧪 <i>Включён тестовый режим оплаты (заглушка): деньги не списываются.</i>"
        if rt.payment_service.is_stub
        else "\n\n🔒 Оплата через ЮKassa (СБП или карта), электронный чек приходит на почту."
    )
    text = (
        f"💎 <b>Пополнение баланса сказок</b>\n{reconcile_note}\n"
        f"Сейчас на счёте: <b>{format_balance_word(credits)}</b>.\n"
        f"Выберите подходящий пакет:{mode_note}"
    )
    s_kb = await _shop_kb_for_user(user_id)
    mid = await edit_or_send(
        bot=bot,
        chat_id=chat_id,
        text=text,
        attachments=[s_kb],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


@payment_router.message_callback(F.callback.payload.startswith("shop:change_email:"))
async def change_receipt_email(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    await event.answer()
    rt = get_runtime()
    if not rt.payment_service.requires_receipt_email:
        return

    parts = event.callback.payload.split(":", 2)
    pack_code = parts[2] if len(parts) == 3 else ""
    pack = TARIFF_PACKS.get(pack_code)
    if not pack:
        return

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            return

    mid = await edit_or_send(
        bot=get_bot(event),
        chat_id=chat_id,
        text=_email_prompt_text(pack, is_change=True),
        attachments=[email_input_kb()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        _, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)
        draft["pending_pack_code"] = pack.code
        if mid:
            draft["ui_message_id"] = mid
        await set_session(conn, user_id, STATE_WAIT_RECEIPT_EMAIL, draft)


@payment_router.message_callback(F.callback.payload.startswith("shop:buy:"))
async def start_purchase(event: MessageCallback):
    chat_id, user_id, first_name = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    if user_id in _BUSY_PAYING or is_debounced("shop:buy", user_id, window_sec=2.0):
        await event.answer(notification="⏳ Создаём заказ, секунду...")
        return

    await event.answer()
    bot = get_bot(event)
    parts = event.callback.payload.split(":", 2)
    pack_code = parts[2] if len(parts) == 3 else ""
    pack = TARIFF_PACKS.get(pack_code)
    if not pack:
        return

    rt = get_runtime()
    _BUSY_PAYING.add(user_id)
    try:
        async with get_user_lock(user_id):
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
                    f"Пакет: <b>{h(pack.title)}</b>\n"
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

            customer_email: str | None = None
            if rt.payment_service.requires_receipt_email:
                async with get_db_connection() as conn:
                    saved_email = await get_user_receipt_email(conn, user_id)

                customer_email = saved_email or rt.config.payment.fallback_receipt_email
                if not customer_email:
                    logger.info("EVENT | payment_email_prompt | user_id=%s | pack=%s", user_id, pack.code)
                    mid = await edit_or_send(
                        bot=bot,
                        chat_id=chat_id,
                        text=_email_prompt_text(pack, is_change=False),
                        attachments=[email_input_kb()],
                        parse_mode=ParseMode.HTML,
                        source_message=event.message,
                    )
                    async with get_db_connection() as conn:
                        _, draft = await get_session(conn, user_id, ttl_seconds=rt.config.bot.fsm_ttl_seconds)
                        draft["pending_pack_code"] = pack.code
                        if mid:
                            draft["ui_message_id"] = mid
                        await set_session(conn, user_id, STATE_WAIT_RECEIPT_EMAIL, draft)
                    return

            await create_and_show_yookassa_invoice(
                bot=bot,
                chat_id=chat_id,
                user_id=user_id,
                pack=pack,
                customer_email=customer_email,
                source_message=event.message,
            )
    finally:
        _BUSY_PAYING.discard(user_id)


@payment_router.message_callback(F.callback.payload.startswith("pay:stub_confirm:"))
async def confirm_stub_payment(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    rt = get_runtime()
    if not rt.payment_service.is_stub:
        await event.answer(notification="Тестовый режим отключён")
        return

    parts = event.callback.payload.split(":", 2)
    payment_id = safe_parse_int(parts[2] if len(parts) == 3 else None)
    if payment_id is None:
        await event.answer(notification="Некорректный номер заказа")
        return

    bot = get_bot(event)
    banned = False
    not_found = False
    credited = False
    added = 0
    new_balance = 0

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            banned = True
        else:
            record = await get_payment_record(conn, payment_id, user_id)
            if not record or record.get("provider") != "stub":
                not_found = True
            else:
                credited, added, new_balance = await complete_payment_and_add_credits(
                    conn=conn,
                    payment_id=payment_id,
                    max_user_id=user_id,
                )

    if banned:
        await event.answer()
        return
    if not_found:
        await event.answer(notification="Платёж не найден")
        return

    if credited:
        logger.info("EVENT | payment_succeeded | user_id=%s | payment_id=%s | via=stub", user_id, payment_id)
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
        attachments=[_menu_kb_for_runtime()],
        parse_mode=ParseMode.HTML,
        source_message=event.message,
    )
    async with get_db_connection() as conn:
        await save_ui_message_id(conn, user_id, mid)


@payment_router.message_callback(F.callback.payload.startswith("pay:check:"))
async def check_yookassa_payment(event: MessageCallback):
    chat_id, user_id, _ = extract_context(event)
    if not is_private_chat(event, chat_id):
        return
    if is_debounced("pay:check", user_id, window_sec=2.0):
        await event.answer(notification="⏳ Проверяем статус оплаты...")
        return

    parts = event.callback.payload.split(":", 2)
    payment_id = safe_parse_int(parts[2] if len(parts) == 3 else None)
    if payment_id is None:
        await event.answer(notification="Некорректный номер заказа")
        return

    bot = get_bot(event)
    banned = False
    record = None

    async with get_db_connection() as conn:
        if await is_user_banned(conn, user_id):
            banned = True
        else:
            record = await get_payment_record(conn, payment_id, user_id)

    if banned:
        await event.answer()
        return

    if not record or not record.get("external_id"):
        await event.answer(notification="Платёж не найден")
        return

    if record["status"] == "succeeded":
        async with get_db_connection() as conn:
            bal = await get_user_credits(conn, user_id)
        await event.answer(notification="✅ Этот заказ уже зачислен!")
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=f"ℹ️ Заказ #{payment_id} уже зачислен. Ваш баланс: <b>{format_balance_word(bal)}</b>.",
            attachments=[_menu_kb_for_runtime()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, mid)
        return

    if record["status"] == "mismatch":
        await event.answer(notification="⚠️ Ошибка проверки параметров платежа")
        return

    outcome, added, new_balance = await _evaluate_yookassa_record(record, via="button")

    if outcome == "error":
        await event.answer(notification="Ошибка связи с ЮKassa, повторите позже")
        return

    if outcome == "mismatch":
        await event.answer(notification="⚠️ Ошибка проверки параметров платежа")
        return

    if outcome in {"succeeded", "already_succeeded"}:
        await event.answer(notification="✅ Оплата подтверждена!")
        msg = (
            f"🎉 <b>Оплата подтверждена!</b>\n"
            f"Начислено: <b>+{format_balance_word(added)}</b>\n"
            f"Текущий баланс: <b>{format_balance_word(new_balance)}</b>"
            if outcome == "succeeded"
            else f"ℹ️ Заказ уже зачислен. Ваш баланс: <b>{format_balance_word(new_balance)}</b>."
        )
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text=msg,
            attachments=[_menu_kb_for_runtime()],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, mid)
    elif outcome == "canceled":
        await event.answer(notification="Платёж отменён")
        s_kb = await _shop_kb_for_user(user_id)
        mid = await edit_or_send(
            bot=bot,
            chat_id=chat_id,
            text="❌ Платёж был отменён. Вы можете выбрать пакет заново.",
            attachments=[s_kb],
            parse_mode=ParseMode.HTML,
            source_message=event.message,
        )
        async with get_db_connection() as conn:
            await save_ui_message_id(conn, user_id, mid)
    else:
        await event.answer(notification="Оплата ещё не поступила — попробуйте через 10 секунд")
