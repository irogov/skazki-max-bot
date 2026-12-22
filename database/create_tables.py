import asyncio
import logging

import aiosqlite

logger = logging.getLogger(__name__)

DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS users (
        max_user_id INTEGER PRIMARY KEY,
        first_name TEXT,
        receipt_email TEXT,
        credits INTEGER NOT NULL DEFAULT 2 CHECK (credits >= 0),
        total_generated INTEGER NOT NULL DEFAULT 0,
        is_banned INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS user_sessions (
        max_user_id INTEGER PRIMARY KEY REFERENCES users(max_user_id) ON DELETE CASCADE,
        state TEXT,
        draft TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL DEFAULT (datetime('now'))
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS generated_tales (
        tale_id INTEGER PRIMARY KEY AUTOINCREMENT,
        max_user_id INTEGER NOT NULL REFERENCES users(max_user_id) ON DELETE CASCADE,
        age_group INTEGER NOT NULL,
        child_name TEXT NOT NULL,
        child_gender TEXT NOT NULL,
        problem_topic TEXT NOT NULL,
        problem_text TEXT NOT NULL,
        extra_detail TEXT,
        title TEXT NOT NULL,
        tale_text TEXT NOT NULL,
        image_filename TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_generated_tales_user_created
        ON generated_tales(max_user_id, created_at DESC);
    """,
    """
    CREATE TABLE IF NOT EXISTS payments (
        payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
        max_user_id INTEGER NOT NULL REFERENCES users(max_user_id) ON DELETE CASCADE,
        pack_code TEXT NOT NULL,
        tales_count INTEGER NOT NULL,
        amount_rub INTEGER NOT NULL,
        provider TEXT NOT NULL,
        external_id TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        paid_at TEXT
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_payments_user_status
        ON payments(max_user_id, status);
    """,
]


async def _run_migrations(conn: aiosqlite.Connection) -> None:
    cur = await conn.execute("PRAGMA table_info(users)")
    columns = {row["name"] for row in await cur.fetchall()}
    await cur.close()

    if "receipt_email" not in columns:
        await conn.execute("ALTER TABLE users ADD COLUMN receipt_email TEXT")
        logger.info("Migrated users table: added column receipt_email")


async def create_tables(conn: aiosqlite.Connection) -> None:
    for stmt in DDL_STATEMENTS:
        await conn.execute(stmt)
    await _run_migrations(conn)
    logger.info("SQLite schema verified / created successfully")


async def _standalone_main() -> None:
    from config.config import load_config
    from database.connection import close_db, get_db_connection, init_db

    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    config = load_config()
    await init_db(config.db.db_path)
    try:
        async with get_db_connection() as conn:
            await create_tables(conn)
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(_standalone_main())
