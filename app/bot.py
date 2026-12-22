import logging

from maxapi import Bot, Dispatcher
from openai import AsyncOpenAI

from app.runtime import AppRuntime, set_runtime
from config.config import load_config
from database.connection import close_db, get_db_connection, init_db
from database.create_tables import create_tables
from handlers.payments import payment_router
from handlers.user import user_router
from services.assets_manager import configure_assets_dirs
from services.payment_service import PaymentService

logger = logging.getLogger(__name__)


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
    )
    payment_service = PaymentService(config.payment)
    bot = Bot(token=config.bot.token)
    set_runtime(
        AppRuntime(
            config=config,
            bot=bot,
            ai_client=ai_client,
            payment_service=payment_service,
        )
    )

    dp = Dispatcher()
    if hasattr(dp, "include_routers"):
        dp.include_routers(user_router, payment_router)
    else:
        dp.include_router(user_router)
        dp.include_router(payment_router)

    try:
        try:
            await bot.delete_webhook()
        except Exception as e:
            logger.debug("delete_webhook skipped: %s", e)

        logger.info("Bot polling started")
        await dp.start_polling(bot)
    finally:
        await ai_client.close()
        await close_db()
