"""PostgreSQL connection pool and the tables for accounts and trip history.

LangGraph's checkpointer keeps the full state of every thread in its own
tables. The tables here only answer "who is this?" and "who owns this thread?".
"""

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from config import get_database_url

# Names are prefixed because the database may be shared with other projects.
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS voyage_users (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS voyage_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    UUID NOT NULL REFERENCES voyage_users(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS voyage_sessions_user ON voyage_sessions (user_id);

CREATE TABLE IF NOT EXISTS voyage_conversations (
    thread_id  TEXT PRIMARY KEY,
    user_id    UUID NOT NULL REFERENCES voyage_users(id) ON DELETE CASCADE,
    title      TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN
        ('running', 'awaiting_approval', 'completed', 'blocked', 'failed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS voyage_conversations_user
    ON voyage_conversations (user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS voyage_login_attempts (
    email      TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS voyage_login_attempts_email
    ON voyage_login_attempts (email, created_at);
"""

# Any fixed number works; it only has to be the same in every app instance.
SCHEMA_LOCK_ID = 7203911


def _create_pool() -> ConnectionPool:
    return ConnectionPool(
        get_database_url(),
        min_size=1,
        max_size=10,
        timeout=15,
        # Replaces connections that died, e.g. after a database restart.
        check=ConnectionPool.check_connection,
        # The first and last settings are the ones PostgresSaver needs.
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "prepare_threshold": 0,
        },
        open=True,
    )


pool = _create_pool()


def create_tables() -> None:
    """Create missing tables. The lock stops two instances from racing."""
    with pool.connection() as connection, connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK_ID,))
        connection.execute(SCHEMA_SQL, prepare=False)  # several statements
