import asyncio
from contextlib import asynccontextmanager
import logging
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

logger = logging.getLogger(__name__)

_db_conn: aiosqlite.Connection | None = None
_db_lock: asyncio.Lock | None = None


async def init_db(db_path: str) -> aiosqlite.Connection:
    global _db_conn, _db_lock

    if db_path != ":memory:":
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        resolved = str(path)
    else:
        resolved = db_path

    conn = await aiosqlite.connect(resolved, isolation_level=None)
    conn.row_factory = aiosqlite.Row

    await conn.execute("PRAGMA foreign_keys = ON;")
    await conn.execute("PRAGMA busy_timeout = 5000;")
    if db_path != ":memory:":
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA synchronous = NORMAL;")

    _db_conn = conn
    _db_lock = asyncio.Lock()
    logger.info("Connected to SQLite database: %s", resolved)
    return conn


async def close_db() -> None:
    global _db_conn, _db_lock
    if _db_conn is not None:
        await _db_conn.close()
        logger.info("SQLite connection closed")
    _db_conn = None
    _db_lock = None


@asynccontextmanager
async def get_db_connection() -> AsyncIterator[aiosqlite.Connection]:
    """
    Provides an exclusive atomic SQLite transaction (BEGIN IMMEDIATE).
    Rolls back cleanly on any BaseException (including asyncio.CancelledError).
    """
    if _db_conn is None or _db_lock is None:
        raise RuntimeError("SQLite database is not initialized. Call init_db() first.")

    async with _db_lock:
        await _db_conn.execute("BEGIN IMMEDIATE")
        try:
            yield _db_conn
            await _db_conn.execute("COMMIT")
        except BaseException:
            try:
                await _db_conn.execute("ROLLBACK")
            except Exception as rollback_err:
                logger.debug("SQLite ROLLBACK skipped/failed: %s", rollback_err)
            raise
