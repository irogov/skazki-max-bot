import asyncio
import logging

import aiosqlite

logger = logging.getLogger(__name__)

DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS users (
        max_user_id INTEGER PRIMARY KEY,
        first_name TEXT,
        chat_id INTEGER,
        receipt_email TEXT,
        credits INTEGER NOT NULL DEFAULT 1 CHECK (credits >= 0),
        total_generated INTEGER NOT NULL DEFAULT 0,
        is_banned INTEGER NOT NULL DEFAULT 0,
        referred_by INTEGER,
        referral_rewarded INTEGER NOT NULL DEFAULT 0,
        referrals_count INTEGER NOT NULL DEFAULT 0,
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
        confirmation_url TEXT,
        receipt_email TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        paid_at TEXT
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_payments_user_status
        ON payments(max_user_id, status);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_payments_status_created
        ON payments(status, created_at);
    """,
]

TABLE_MIGRATIONS: list[tuple[str, str, str]] = [
    ("users", "receipt_email", "ALTER TABLE users ADD COLUMN receipt_email TEXT"),
    ("users", "chat_id", "ALTER TABLE users ADD COLUMN chat_id INTEGER"),
    ("users", "referred_by", "ALTER TABLE users ADD COLUMN referred_by INTEGER"),
    ("users", "referral_rewarded", "ALTER TABLE users ADD COLUMN referral_rewarded INTEGER NOT NULL DEFAULT 0"),
    ("users", "referrals_count", "ALTER TABLE users ADD COLUMN referrals_count INTEGER NOT NULL DEFAULT 0"),
    ("payments", "confirmation_url", "ALTER TABLE payments ADD COLUMN confirmation_url TEXT"),
    ("payments", "receipt_email", "ALTER TABLE payments ADD COLUMN receipt_email TEXT"),
]


async def _run_migrations(conn: aiosqlite.Connection) -> None:
    for table_name, col_name, alter_sql in TABLE_MIGRATIONS:
        cur = await conn.execute(f"PRAGMA table_info({table_name})")
        columns = {row["name"] for row in await cur.fetchall()}
        await cur.close()
        if col_name not in columns:
            await conn.execute(alter_sql)
            logger.info("Migrated %s table: added column %s", table_name, col_name)

    await conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_users_referred_by
            ON users(referred_by);
        """
    )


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
