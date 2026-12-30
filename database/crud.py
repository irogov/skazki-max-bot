from datetime import datetime, timezone
import json
from typing import Any

import aiosqlite


async def _user_exists_and_active(conn: aiosqlite.Connection, max_user_id: int) -> bool:
    cur = await conn.execute(
        "SELECT is_banned FROM users WHERE max_user_id = ?",
        (max_user_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    return row is not None and not bool(row["is_banned"])


async def ensure_user(
    conn: aiosqlite.Connection,
    max_user_id: int,
    first_name: str | None = None,
    initial_credits: int = 1,
    chat_id: int | None = None,
    referred_by: int | None = None,
    invited_bonus: int = 0,
) -> tuple[dict[str, Any], bool]:
    # Never persist a group/negative chat_id as the user's private DM chat
    safe_chat_id = int(chat_id) if (chat_id is not None and int(chat_id) > 0) else None

    valid_referrer: int | None = None
    if referred_by is not None and int(referred_by) != int(max_user_id):
        if await _user_exists_and_active(conn, int(referred_by)):
            valid_referrer = int(referred_by)

    start_credits = max(0, int(initial_credits)) + (
        max(0, int(invited_bonus)) if valid_referrer is not None else 0
    )

    cur = await conn.execute(
        """
        INSERT OR IGNORE INTO users (max_user_id, first_name, chat_id, credits, referred_by)
        VALUES (?, ?, ?, ?, ?)
        """,
        (max_user_id, first_name, safe_chat_id, start_credits, valid_referrer),
    )
    is_new = cur.rowcount == 1
    await cur.close()

    if not is_new and (first_name or safe_chat_id is not None):
        await conn.execute(
            """
            UPDATE users
            SET first_name = COALESCE(?, first_name),
                chat_id = COALESCE(?, chat_id)
            WHERE max_user_id = ?
            """,
            (first_name, safe_chat_id, max_user_id),
        )

    cur = await conn.execute(
        """
        SELECT max_user_id, first_name, chat_id, credits, total_generated,
               is_banned, referred_by, referral_rewarded, referrals_count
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
            "chat_id": int(row["chat_id"]) if row["chat_id"] is not None else None,
            "credits": int(row["credits"]),
            "total_generated": int(row["total_generated"]),
            "is_banned": bool(row["is_banned"]),
            "referred_by": int(row["referred_by"]) if row["referred_by"] is not None else None,
            "referral_rewarded": bool(row["referral_rewarded"]),
            "referrals_count": int(row["referrals_count"]),
            "referral_applied": bool(is_new and valid_referrer is not None),
        },
        is_new,
    )


async def is_user_banned(conn: aiosqlite.Connection, max_user_id: int) -> bool:
    cur = await conn.execute(
        "SELECT is_banned FROM users WHERE max_user_id = ?",
        (max_user_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    return bool(row["is_banned"]) if row else False


async def set_user_banned(conn: aiosqlite.Connection, max_user_id: int, banned: bool) -> bool:
    cur = await conn.execute(
        "UPDATE users SET is_banned = ? WHERE max_user_id = ?",
        (1 if banned else 0, max_user_id),
    )
    updated = cur.rowcount > 0
    await cur.close()
    return updated


async def get_user_credits(conn: aiosqlite.Connection, max_user_id: int) -> int:
    cur = await conn.execute(
        "SELECT credits FROM users WHERE max_user_id = ?",
        (max_user_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    return int(row["credits"]) if row else 0


async def set_user_credits(conn: aiosqlite.Connection, max_user_id: int, credits: int) -> int | None:
    safe_credits = max(0, int(credits))
    cur = await conn.execute(
        "UPDATE users SET credits = ? WHERE max_user_id = ?",
        (safe_credits, max_user_id),
    )
    updated = cur.rowcount > 0
    await cur.close()
    if not updated:
        return None
    return safe_credits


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
    """Refunds 1 credit if story generation or delivery fails."""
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


async def add_credits(conn: aiosqlite.Connection, max_user_id: int, count: int) -> int | None:
    cur = await conn.execute(
        """
        UPDATE users
        SET credits = MAX(0, credits + ?)
        WHERE max_user_id = ?
        """,
        (int(count), max_user_id),
    )
    updated = cur.rowcount > 0
    await cur.close()
    if not updated:
        return None
    return await get_user_credits(conn, max_user_id)


# ---------- Referrals ----------

async def get_referral_stats(
    conn: aiosqlite.Connection,
    max_user_id: int,
    bonus_per_referral: int = 1,
) -> dict[str, int]:
    cur = await conn.execute(
        "SELECT COUNT(*) AS cnt FROM users WHERE referred_by = ?",
        (max_user_id,),
    )
    invited_row = await cur.fetchone()
    await cur.close()

    cur = await conn.execute(
        "SELECT referrals_count FROM users WHERE max_user_id = ?",
        (max_user_id,),
    )
    user_row = await cur.fetchone()
    await cur.close()

    invited_total = int(invited_row["cnt"]) if invited_row else 0
    rewarded_count = int(user_row["referrals_count"]) if user_row else 0
    return {
        "invited_total": invited_total,
        "rewarded_count": rewarded_count,
        "credits_earned": rewarded_count * max(0, int(bonus_per_referral)),
    }


async def reward_referrer_if_eligible(
    conn: aiosqlite.Connection,
    invited_user_id: int,
    bonus_tales: int = 1,
    max_rewards: int = 3,
) -> dict[str, Any] | None:
    """
    Idempotently awards bonus_tales to the inviter after the invited user
    successfully generates their first fairytale, respecting max_rewards hard cap.
    """
    if bonus_tales <= 0 or max_rewards <= 0:
        return None

    cur = await conn.execute(
        """
        SELECT referred_by, referral_rewarded
        FROM users
        WHERE max_user_id = ?
        """,
        (invited_user_id,),
    )
    invited = await cur.fetchone()
    await cur.close()
    if not invited or invited["referred_by"] is None or int(invited["referral_rewarded"]) != 0:
        return None

    referrer_id = int(invited["referred_by"])
    if referrer_id == int(invited_user_id):
        return None

    cur = await conn.execute(
        """
        SELECT chat_id, referrals_count, is_banned
        FROM users
        WHERE max_user_id = ?
        """,
        (referrer_id,),
    )
    referrer = await cur.fetchone()
    await cur.close()
    if not referrer or bool(referrer["is_banned"]):
        return None

    cur = await conn.execute(
        """
        UPDATE users
        SET referral_rewarded = 1
        WHERE max_user_id = ? AND referral_rewarded = 0
        """,
        (invited_user_id,),
    )
    marked = cur.rowcount
    await cur.close()
    if marked == 0:
        return None

    if int(referrer["referrals_count"]) >= int(max_rewards):
        return None

    await conn.execute(
        """
        UPDATE users
        SET credits = credits + ?,
            referrals_count = referrals_count + 1
        WHERE max_user_id = ?
        """,
        (int(bonus_tales), referrer_id),
    )
    new_balance = await get_user_credits(conn, referrer_id)
    ref_chat_id = int(referrer["chat_id"]) if (referrer["chat_id"] is not None and int(referrer["chat_id"]) > 0) else None
    return {
        "referrer_id": referrer_id,
        "referrer_chat_id": ref_chat_id,
        "bonus": int(bonus_tales),
        "new_balance": new_balance,
        "referrals_count": int(referrer["referrals_count"]) + 1,
        "max_rewards": int(max_rewards),
    }


async def get_admin_stats(conn: aiosqlite.Connection) -> dict[str, int]:
    cur = await conn.execute(
        """
        SELECT
            COUNT(*) AS total_users,
            SUM(CASE WHEN total_generated > 0 THEN 1 ELSE 0 END) AS active_users,
            SUM(CASE WHEN is_banned = 1 THEN 1 ELSE 0 END) AS banned_users,
            SUM(CASE WHEN referred_by IS NOT NULL THEN 1 ELSE 0 END) AS referred_users,
            COALESCE(SUM(referrals_count), 0) AS rewarded_referrals
        FROM users
        """
    )
    u = await cur.fetchone()
    await cur.close()

    cur = await conn.execute("SELECT COUNT(*) AS total_tales FROM generated_tales")
    t = await cur.fetchone()
    await cur.close()

    cur = await conn.execute(
        """
        SELECT
            SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END) AS paid_count,
            COALESCE(SUM(CASE WHEN status = 'succeeded' THEN amount_rub ELSE 0 END), 0) AS revenue_rub,
            SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_count
        FROM payments
        """
    )
    p = await cur.fetchone()
    await cur.close()

    return {
        "total_users": int(u["total_users"] or 0),
        "active_users": int(u["active_users"] or 0),
        "banned_users": int(u["banned_users"] or 0),
        "referred_users": int(u["referred_users"] or 0),
        "rewarded_referrals": int(u["rewarded_referrals"] or 0),
        "total_tales": int(t["total_tales"] or 0),
        "paid_count": int(p["paid_count"] or 0),
        "revenue_rub": int(p["revenue_rub"] or 0),
        "pending_count": int(p["pending_count"] or 0),
    }


# ---------- Dialog session (DB-backed FSM with TTL + active UI screen tracking) ----------

def _is_session_expired(updated_at_str: str | None, ttl_seconds: int) -> bool:
    if not updated_at_str or ttl_seconds <= 0:
        return False
    try:
        dt = datetime.strptime(updated_at_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    age = (datetime.now(timezone.utc) - dt).total_seconds()
    return age > ttl_seconds


async def get_session(
    conn: aiosqlite.Connection,
    max_user_id: int,
    ttl_seconds: int = 7200,
) -> tuple[str | None, dict[str, Any]]:
    cur = await conn.execute(
        """
        SELECT state, draft, updated_at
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
        parsed = json.loads(raw_draft)
        draft = dict(parsed) if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        draft = {}

    state = row["state"]
    has_wizard_fields = any(k != "ui_message_id" for k in draft)
    if (state is not None or has_wizard_fields) and _is_session_expired(row["updated_at"], ttl_seconds):
        preserved_mid = draft.get("ui_message_id")
        clean_draft: dict[str, Any] = {"ui_message_id": preserved_mid} if preserved_mid else {}
        await set_session(conn, max_user_id, None, clean_draft)
        return None, clean_draft

    return state, draft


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


# ---------- Tales history (with pagination & used-images lookup) ----------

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


async def delete_generated_tale(conn: aiosqlite.Connection, tale_id: int) -> None:
    await conn.execute("DELETE FROM generated_tales WHERE tale_id = ?", (tale_id,))


async def get_user_used_images(conn: aiosqlite.Connection, max_user_id: int) -> set[str]:
    cur = await conn.execute(
        """
        SELECT DISTINCT image_filename
        FROM generated_tales
        WHERE max_user_id = ? AND image_filename IS NOT NULL
        """,
        (max_user_id,),
    )
    rows = await cur.fetchall()
    await cur.close()
    return {str(r["image_filename"]) for r in rows if r["image_filename"]}


async def count_user_tales(conn: aiosqlite.Connection, max_user_id: int) -> int:
    cur = await conn.execute(
        "SELECT COUNT(*) AS cnt FROM generated_tales WHERE max_user_id = ?",
        (max_user_id,),
    )
    row = await cur.fetchone()
    await cur.close()
    return int(row["cnt"]) if row else 0


async def list_user_tales(
    conn: aiosqlite.Connection,
    max_user_id: int,
    limit: int = 6,
    offset: int = 0,
) -> list[dict[str, Any]]:
    cur = await conn.execute(
        """
        SELECT tale_id, title, child_name, age_group, problem_topic, created_at
        FROM generated_tales
        WHERE max_user_id = ?
        ORDER BY tale_id DESC
        LIMIT ? OFFSET ?
        """,
        (max_user_id, limit, max(0, offset)),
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
    confirmation_url: str | None = None,
    receipt_email: str | None = None,
) -> int:
    clean_email = receipt_email.strip() if receipt_email else None
    cur = await conn.execute(
        """
        INSERT INTO payments (
            max_user_id, pack_code, tales_count, amount_rub,
            provider, external_id, confirmation_url, receipt_email, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')
        """,
        (
            max_user_id,
            pack_code,
            tales_count,
            amount_rub,
            provider,
            external_id,
            confirmation_url,
            clean_email,
        ),
    )
    payment_id = int(cur.lastrowid)
    await cur.close()
    return payment_id


async def update_payment_external_details(
    conn: aiosqlite.Connection,
    payment_id: int,
    external_id: str,
    confirmation_url: str | None = None,
) -> None:
    await conn.execute(
        "UPDATE payments SET external_id = ?, confirmation_url = ? WHERE payment_id = ?",
        (external_id, confirmation_url, payment_id),
    )


async def update_payment_external_id(
    conn: aiosqlite.Connection,
    payment_id: int,
    external_id: str,
) -> None:
    await conn.execute(
        "UPDATE payments SET external_id = ? WHERE payment_id = ?",
        (external_id, payment_id),
    )


async def update_payment_status(
    conn: aiosqlite.Connection,
    payment_id: int,
    status: str,
) -> None:
    await conn.execute(
        "UPDATE payments SET status = ? WHERE payment_id = ? AND status = 'pending'",
        (status, payment_id),
    )


async def get_payment_record(
    conn: aiosqlite.Connection,
    payment_id: int,
    max_user_id: int,
) -> dict[str, Any] | None:
    cur = await conn.execute(
        """
        SELECT payment_id, max_user_id, pack_code, tales_count, amount_rub,
               provider, external_id, confirmation_url, receipt_email, status, created_at, paid_at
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
        "confirmation_url": r["confirmation_url"],
        "receipt_email": r["receipt_email"],
        "status": r["status"],
        "created_at": r["created_at"],
        "paid_at": r["paid_at"],
    }


async def find_recent_pending_payment_for_pack(
    conn: aiosqlite.Connection,
    max_user_id: int,
    pack_code: str,
    max_age_minutes: int = 45,
) -> dict[str, Any] | None:
    modifier = f"-{int(max_age_minutes)} minutes"
    cur = await conn.execute(
        """
        SELECT payment_id, max_user_id, pack_code, tales_count, amount_rub,
               provider, external_id, confirmation_url, receipt_email, status, created_at, paid_at
        FROM payments
        WHERE max_user_id = ?
          AND pack_code = ?
          AND provider = 'yookassa'
          AND status = 'pending'
          AND external_id IS NOT NULL
          AND created_at >= datetime('now', ?)
        ORDER BY payment_id DESC
        LIMIT 1
        """,
        (max_user_id, pack_code, modifier),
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
        "external_id": str(r["external_id"]),
        "confirmation_url": r["confirmation_url"],
        "receipt_email": r["receipt_email"],
        "status": r["status"],
        "created_at": r["created_at"],
        "paid_at": r["paid_at"],
    }


async def list_recent_pending_yookassa_payments(
    conn: aiosqlite.Connection,
    max_age_minutes: int = 45,
    max_user_id: int | None = None,
) -> list[dict[str, Any]]:
    modifier = f"-{int(max_age_minutes)} minutes"
    if max_user_id is not None:
        cur = await conn.execute(
            """
            SELECT p.payment_id, p.max_user_id, p.pack_code, p.tales_count, p.amount_rub,
                   p.external_id, p.confirmation_url, p.receipt_email, p.created_at, u.chat_id
            FROM payments p
            JOIN users u ON u.max_user_id = p.max_user_id
            WHERE p.provider = 'yookassa'
              AND p.status = 'pending'
              AND p.external_id IS NOT NULL
              AND p.max_user_id = ?
              AND p.created_at >= datetime('now', ?)
            ORDER BY p.payment_id DESC
            """,
            (max_user_id, modifier),
        )
    else:
        cur = await conn.execute(
            """
            SELECT p.payment_id, p.max_user_id, p.pack_code, p.tales_count, p.amount_rub,
                   p.external_id, p.confirmation_url, p.receipt_email, p.created_at, u.chat_id
            FROM payments p
            JOIN users u ON u.max_user_id = p.max_user_id
            WHERE p.provider = 'yookassa'
              AND p.status = 'pending'
              AND p.external_id IS NOT NULL
              AND p.created_at >= datetime('now', ?)
            ORDER BY p.payment_id ASC
            """,
            (modifier,),
        )
    rows = await cur.fetchall()
    await cur.close()
    return [
        {
            "payment_id": int(r["payment_id"]),
            "max_user_id": int(r["max_user_id"]),
            "pack_code": r["pack_code"],
            "tales_count": int(r["tales_count"]),
            "amount_rub": int(r["amount_rub"]),
            "external_id": str(r["external_id"]),
            "confirmation_url": r["confirmation_url"],
            "receipt_email": r["receipt_email"],
            "created_at": r["created_at"],
            "chat_id": int(r["chat_id"]) if (r["chat_id"] is not None and int(r["chat_id"]) > 0) else None,
        }
        for r in rows
    ]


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
    return True, tales_count, int(new_balance or 0)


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
