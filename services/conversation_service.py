"""Which user owns which LangGraph thread, and what state it is in.

Every query filters by user_id, so another user's thread looks exactly like
one that doesn't exist.
"""

from typing import Any

from database import pool

TITLE_LENGTH = 80
HISTORY_LIMIT = 100

# A run that has shown no result for this long died with its server.
STALE_AFTER = "interval '15 minutes'"


def create(thread_id: str, user_id: str, message: str) -> None:
    title = " ".join(message.split())
    if len(title) > TITLE_LENGTH:
        title = title[: TITLE_LENGTH - 1].rstrip() + "…"

    with pool.connection() as connection:
        connection.execute(
            """
            INSERT INTO voyage_conversations (thread_id, user_id, title, status)
            VALUES (%s, %s, %s, 'running')
            """,
            (thread_id, user_id, title),
        )


def set_status(thread_id: str, status: str) -> None:
    with pool.connection() as connection:
        connection.execute(
            """
            UPDATE voyage_conversations SET status = %s, updated_at = now()
            WHERE thread_id = %s
            """,
            (status, thread_id),
        )


def claim_for_review(thread_id: str, user_id: str) -> bool:
    """Take a waiting thread for one approval or revision.

    It's a single UPDATE, so of two clicks at the same moment only one wins.
    """
    with pool.connection() as connection:
        row = connection.execute(
            """
            UPDATE voyage_conversations SET status = 'running', updated_at = now()
            WHERE thread_id = %s AND user_id = %s AND status = 'awaiting_approval'
            RETURNING thread_id
            """,
            (thread_id, user_id),
        ).fetchone()
    return row is not None


_SELECT = f"""
    SELECT thread_id, title, updated_at,
           CASE WHEN status = 'running' AND updated_at < now() - {STALE_AFTER}
                THEN 'failed' ELSE status END AS status
    FROM voyage_conversations
"""


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "updated_at": row["updated_at"].isoformat()}


def get(thread_id: str, user_id: str) -> dict[str, Any] | None:
    with pool.connection() as connection:
        row = connection.execute(
            _SELECT + "WHERE thread_id = %s AND user_id = %s",
            (thread_id, user_id),
        ).fetchone()
    return _public(row) if row else None


def list_for_user(user_id: str) -> list[dict[str, Any]]:
    with pool.connection() as connection:
        rows = connection.execute(
            _SELECT + "WHERE user_id = %s ORDER BY updated_at DESC LIMIT %s",
            (user_id, HISTORY_LIMIT),
        ).fetchall()
    return [_public(row) for row in rows]
