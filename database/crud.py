from datetime import datetime, timezone
import json
from typing import Any

import aiosqlite


async def ensure_user(
    conn: aiosqlite.Connection,
    max_user_id: int,
    first_name: str | None = None,
    initial_credits: int = 2,
) -> tuple[dict[str, Any], bool]:
    cur = await conn.execute(
        """
        INSERT OR IGNORE INTO users (max_user_id, first_name, credits)
        VALUES (?, ?, ?)
        """,
        (max_user_id, first_name, initial_credits),
    )
    is_new = cur.rowcount == 1
    await cur.close()

    if not is_new and first_name:
        await conn.execute(
            """
            UPDATE users
            SET first_name = COALESCE(?, first_name)
            WHERE max_user_id = ?
            """,
            (first_name, max_user_id),
        )

    cur = await conn.execute(
        """
        SELECT max_user_id, first_name, credits, total_generated, is_banned
        FROM users
        WHERE max_user_id = ?
        """,
        (max_user_id,),
    )
    row = await cur.fetchone()
    await cur.close()

    return (
        {
            "max_user_id": int(row["max_user_id"]),
            "first_name": row["first_name"],
            "credits": int(row["credits"]),
            "total_generated": int(row["total_generated"]),
            "is_banned": bool(row["is_banned"]),
        },
        is_new,
    )


async def get_user_credits(conn: aiosqlite.Connection, max_user_id: int) -> int:
    cur = await conn.execute(
        "SELECT credits FROM users WHERE max_user_id = ?",
        (max_user_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    return int(row["credits"]) if row else 0


async def consume_credit(conn: aiosqlite.Connection, max_user_id: int) -> int | None:
    """Atomically deducts 1 credit. Returns remaining credits or None if balance is 0."""
    cur = await conn.execute(
        """
        UPDATE users
        SET credits = credits - 1,
            total_generated = total_generated + 1
        WHERE max_user_id = ? AND credits > 0
        """,
        (max_user_id,),
    )
    updated = cur.rowcount
    await cur.close()
    if updated == 0:
        return None
    return await get_user_credits(conn, max_user_id)


async def refund_credit(conn: aiosqlite.Connection, max_user_id: int) -> int:
    """Refunds 1 credit if story generation fails due to an API error."""
    await conn.execute(
        """
        UPDATE users
        SET credits = credits + 1,
            total_generated = CASE WHEN total_generated > 0 THEN total_generated - 1 ELSE 0 END
        WHERE max_user_id = ?
        """,
        (max_user_id,),
    )
    return await get_user_credits(conn, max_user_id)


async def add_credits(conn: aiosqlite.Connection, max_user_id: int, count: int) -> int:
    await conn.execute(
        """
        UPDATE users
        SET credits = credits + ?
        WHERE max_user_id = ?
        """,
        (count, max_user_id),
    )
    return await get_user_credits(conn, max_user_id)


# ---------- Dialog session (DB-backed FSM + active UI screen tracking) ----------

async def get_session(
    conn: aiosqlite.Connection,
    max_user_id: int,
) -> tuple[str | None, dict[str, Any]]:
    cur = await conn.execute(
        """
        SELECT state, draft
        FROM user_sessions
        WHERE max_user_id = ?
        """,
        (max_user_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    if not row:
        return None, {}
    raw_draft = row["draft"] or "{}"
    try:
        draft = json.loads(raw_draft)
    except json.JSONDecodeError:
        draft = {}
    return row["state"], dict(draft)


async def set_session(
    conn: aiosqlite.Connection,
    max_user_id: int,
    state: str | None,
    draft: dict[str, Any],
) -> None:
    draft_json = json.dumps(draft, ensure_ascii=False)
    await conn.execute(
        """
        INSERT INTO user_sessions (max_user_id, state, draft, updated_at)
        VALUES (?, ?, ?, datetime('now'))
        ON CONFLICT(max_user_id) DO UPDATE SET
            state = excluded.state,
            draft = excluded.draft,
            updated_at = datetime('now')
        """,
        (max_user_id, state, draft_json),
    )


async def reset_wizard(
    conn: aiosqlite.Connection,
    max_user_id: int,
    ui_message_id: str | None = None,
) -> None:
    """Clears wizard state and answers while storing the active UI message ID."""
    draft: dict[str, Any] = {}
    if ui_message_id:
        draft["ui_message_id"] = ui_message_id
    await set_session(conn, max_user_id, None, draft)


async def save_ui_message_id(
    conn: aiosqlite.Connection,
    max_user_id: int,
    ui_message_id: str | None,
) -> None:
    state, draft = await get_session(conn, max_user_id)
    if ui_message_id:
        draft["ui_message_id"] = ui_message_id
    else:
        draft.pop("ui_message_id", None)
    await set_session(conn, max_user_id, state, draft)


async def get_ui_message_id(
    conn: aiosqlite.Connection,
    max_user_id: int,
) -> str | None:
    _, draft = await get_session(conn, max_user_id)
    val = draft.get("ui_message_id")
    return str(val) if val else None


async def clear_session(conn: aiosqlite.Connection, max_user_id: int) -> None:
    await conn.execute(
        "DELETE FROM user_sessions WHERE max_user_id = ?",
        (max_user_id,),
    )


# ---------- Tales history ----------

async def save_generated_tale(
    conn: aiosqlite.Connection,
    max_user_id: int,
    age_group: int,
    child_name: str,
    child_gender: str,
    problem_topic: str,
    problem_text: str,
    extra_detail: str | None,
    title: str,
    tale_text: str,
    image_filename: str | None,
) -> int:
    cur = await conn.execute(
        """
        INSERT INTO generated_tales (
            max_user_id, age_group, child_name, child_gender,
            problem_topic, problem_text, extra_detail,
            title, tale_text, image_filename
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            max_user_id,
            age_group,
            child_name,
            child_gender,
            problem_topic,
            problem_text,
            extra_detail,
            title,
            tale_text,
            image_filename,
        ),
    )
    tale_id = int(cur.lastrowid)
    await cur.close()
    return tale_id


async def list_user_tales(
    conn: aiosqlite.Connection,
    max_user_id: int,
    limit: int = 10,
) -> list[dict[str, Any]]:
    cur = await conn.execute(
        """
        SELECT tale_id, title, child_name, age_group, problem_topic, created_at
        FROM generated_tales
        WHERE max_user_id = ?
        ORDER BY tale_id DESC
        LIMIT ?
        """,
        (max_user_id, limit),
    )
    rows = await cur.fetchall()
    await cur.close()
    return [
        {
            "tale_id": int(r["tale_id"]),
            "title": r["title"],
            "child_name": r["child_name"],
            "age_group": int(r["age_group"]),
            "problem_topic": r["problem_topic"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


async def get_user_tale(
    conn: aiosqlite.Connection,
    max_user_id: int,
    tale_id: int,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT
            tale_id, age_group, child_name, child_gender,
            problem_topic, problem_text, extra_detail,
            title, tale_text, image_filename, created_at
        FROM generated_tales
        WHERE tale_id = ? AND max_user_id = ?
        """,
        (tale_id, max_user_id),
    )
    r = await cur.fetchone()
    await cur.close()
    if not r:
        return None
    return {
        "tale_id": int(r["tale_id"]),
        "age_group": int(r["age_group"]),
        "child_name": r["child_name"],
        "child_gender": r["child_gender"],
        "problem_topic": r["problem_topic"],
        "problem_text": r["problem_text"],
        "extra_detail": r["extra_detail"],
        "title": r["title"],
        "tale_text": r["tale_text"],
        "image_filename": r["image_filename"],
        "created_at": r["created_at"],
    }


# ---------- Payments ----------

async def create_payment_record(
    conn: aiosqlite.Connection,
    max_user_id: int,
    pack_code: str,
    tales_count: int,
    amount_rub: int,
    provider: str,
    external_id: str | None = None,
) -> int:
    cur = await conn.execute(
        """
        INSERT INTO payments (
            max_user_id, pack_code, tales_count, amount_rub, provider, external_id, status
        )
        VALUES (?, ?, ?, ?, ?, ?, 'pending')
        """,
        (max_user_id, pack_code, tales_count, amount_rub, provider, external_id),
    )
    payment_id = int(cur.lastrowid)
    await cur.close()
    return payment_id


async def update_payment_external_id(
    conn: aiosqlite.Connection,
    payment_id: int,
    external_id: str,
) -> None:
    await conn.execute(
        "UPDATE payments SET external_id = ? WHERE payment_id = ?",
        (external_id, payment_id),
    )


async def get_payment_record(
    conn: aiosqlite.Connection,
    payment_id: int,
    max_user_id: int,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT payment_id, max_user_id, pack_code, tales_count, amount_rub,
               provider, external_id, status, created_at, paid_at
        FROM payments
        WHERE payment_id = ? AND max_user_id = ?
        """,
        (payment_id, max_user_id),
    )
    r = await cur.fetchone()
    await cur.close()
    if not r:
        return None
    return {
        "payment_id": int(r["payment_id"]),
        "max_user_id": int(r["max_user_id"]),
        "pack_code": r["pack_code"],
        "tales_count": int(r["tales_count"]),
        "amount_rub": int(r["amount_rub"]),
        "provider": r["provider"],
        "external_id": r["external_id"],
        "status": r["status"],
        "created_at": r["created_at"],
        "paid_at": r["paid_at"],
    }


async def complete_payment_and_add_credits(
    conn: aiosqlite.Connection,
    payment_id: int,
    max_user_id: int,
) -> tuple[bool, int, int]:
    """
    Idempotently marks a payment as succeeded and credits the user's balance.
    Returns (was_newly_credited, tales_added, new_balance).
    """
    cur = await conn.execute(
        """
        SELECT status, tales_count
        FROM payments
        WHERE payment_id = ? AND max_user_id = ?
        """,
        (payment_id, max_user_id),
    )
    row = await cur.fetchone()
    await cur.close()
    if not row:
        return False, 0, await get_user_credits(conn, max_user_id)

    status = row["status"]
    tales_count = int(row["tales_count"])
    if status == "succeeded":
        return False, 0, await get_user_credits(conn, max_user_id)

    now_utc = datetime.now(timezone.utc).isoformat()
    await conn.execute(
        """
        UPDATE payments
        SET status = 'succeeded', paid_at = ?
        WHERE payment_id = ?
        """,
        (now_utc, payment_id),
    )
    new_balance = await add_credits(conn, max_user_id, tales_count)
    return True, tales_count, new_balance


async def get_user_receipt_email(conn: aiosqlite.Connection, max_user_id: int) -> str | None:
    cur = await conn.execute(
        "SELECT receipt_email FROM users WHERE max_user_id = ?",
        (max_user_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    val = row["receipt_email"] if row else None
    return str(val).strip() if val else None


async def set_user_receipt_email(
    conn: aiosqlite.Connection,
    max_user_id: int,
    email: str,
) -> None:
    await conn.execute(
        "UPDATE users SET receipt_email = ? WHERE max_user_id = ?",
        (email.strip(), max_user_id),
    )
