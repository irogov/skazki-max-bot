import asyncio
import contextlib
import logging
import time

from maxapi import Bot, Dispatcher
from openai import AsyncOpenAI

from app.runtime import AppRuntime, set_runtime
from config.config import load_config
from database.connection import close_db, get_db_connection, init_db
from database.create_tables import create_tables
from handlers.payments import payment_polling_loop, payment_router
from handlers.user import has_active_generations, user_router
from services.assets_manager import configure_assets_dirs
from services.payment_service import PaymentService

logger = logging.getLogger(__name__)


async def _resolve_bot_username(bot: Bot, fallback: str) -> str:
    if fallback:
        return fallback.lstrip("@")
    try:
        me = await bot.get_me()
        username = getattr(me, "username", None)
        if username:
            return str(username).lstrip("@")
    except Exception as e:
        logger.warning("Could not fetch bot username via get_me(): %s", e)
    return ""


def _log_background_task_result(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("Background task %s crashed unexpectedly", task.get_name(), exc_info=exc)


async def _drain_active_work(max_wait_sec: float = 15.0) -> None:
    deadline = time.monotonic() + max_wait_sec
    while has_active_generations() and time.monotonic() < deadline:
        await asyncio.sleep(0.25)


async def _close_bot_session_safe(bot: Bot) -> None:
    try:
        if hasattr(bot, "close_session"):
            await bot.close_session()
        elif getattr(bot, "session", None) is not None and hasattr(bot.session, "close"):
            await bot.session.close()
    except Exception as e:
        logger.debug("Bot session close skipped/failed: %s", e)


async def run_bot() -> None:
    config = load_config()
    logging.basicConfig(level=config.log.level, format=config.log.format)

    config.db.data_dir.mkdir(parents=True, exist_ok=True)
    configure_assets_dirs(config.db.extra_assets_dirs)

    logger.info(
        "Starting Skazki MAX bot (data_dir=%s, db=%s, payment_mode=%s)...",
        config.db.data_dir,
        config.db.db_path,
        config.payment.mode,
    )

    await init_db(config.db.db_path)
    async with get_db_connection() as conn:
        await create_tables(conn)

    ai_client = AsyncOpenAI(
        api_key=config.ai.api_key,
        base_url=config.ai.base_url,
        timeout=config.ai.timeout_sec,
        max_retries=2,
    )
    payment_service = PaymentService(config.payment)
    bot = Bot(token=config.bot.token)
    resolved_username = await _resolve_bot_username(bot, config.bot.bot_username)

    runtime = AppRuntime(
        config=config,
        bot=bot,
        ai_client=ai_client,
        payment_service=payment_service,
        bot_username=resolved_username,
    )
    set_runtime(runtime)

    if config.bot.is_referral_enabled and not runtime.get_resolved_username():
        logger.error(
            "BOT_USERNAME could not be resolved via get_me() or .env; "
            "referral deep-links are disabled until BOT_USERNAME is configured."
        )

    dp = Dispatcher()
    if hasattr(dp, "include_routers"):
        dp.include_routers(user_router, payment_router)
    else:
        dp.include_router(user_router)
        dp.include_router(payment_router)

    poll_task: asyncio.Task | None = None
    try:
        try:
            await bot.delete_webhook()
        except Exception as e:
            logger.debug("delete_webhook skipped: %s", e)

        if not payment_service.is_stub:
            poll_task = asyncio.create_task(payment_polling_loop(bot), name="yookassa_payment_poller")
            poll_task.add_done_callback(_log_background_task_result)
            logger.info(
                "Background payment poller started (interval=%ss, window=%sm)",
                config.payment.poll_interval_sec,
                config.payment.poll_window_min,
            )

        logger.info("Bot polling started")
        await dp.start_polling(bot)
    finally:
        if poll_task is not None:
            poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poll_task
        await _drain_active_work(max_wait_sec=15.0)
        await _close_bot_session_safe(bot)
        await ai_client.close()
        await close_db()
