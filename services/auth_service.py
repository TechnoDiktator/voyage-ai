"""Sign-up, login and sessions.

Passwords are stored as argon2id hashes. A session is a random token: the
browser keeps the token in a cookie, the database keeps only its SHA-256, so a
leaked table can't be used to log in.
"""

import hashlib
import re
import secrets
import threading
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from psycopg.errors import UniqueViolation

from database import pool

SESSION_DAYS = 7
MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 128
MAX_EMAIL_LENGTH = 254
MAX_FAILED_LOGINS = 10
FAILED_LOGIN_WINDOW_MINUTES = 15

EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

# OWASP's low-memory setting: 19 MiB per hash. At most four run at once, so a
# burst of logins can't use up the memory of a small server.
_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
_hash_slots = threading.BoundedSemaphore(4)


class AuthError(Exception):
    """A problem the user may see, with its HTTP status."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _hash_password(password: str) -> str:
    with _hash_slots:
        return _hasher.hash(password)


def _password_matches(password_hash: str, password: str) -> bool:
    with _hash_slots:
        try:
            return _hasher.verify(password_hash, password)
        except (VerificationError, InvalidHashError):
            return False


# Checked when the email is unknown, so both cases take equally long.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _public_user(row: dict[str, Any]) -> dict[str, str]:
    return {"id": str(row["id"]), "email": row["email"]}


def _create_session(connection, user_id) -> str:
    token = secrets.token_urlsafe(32)
    connection.execute("DELETE FROM voyage_sessions WHERE expires_at < now()")
    connection.execute(
        """
        INSERT INTO voyage_sessions (token_hash, user_id, expires_at)
        VALUES (%s, %s, now() + make_interval(days => %s))
        """,
        (_hash_token(token), user_id, SESSION_DAYS),
    )
    return token


def sign_up(email: str, password: str) -> tuple[dict[str, str], str]:
    """Create an account and log in. Returns the user and a session token."""
    email = _normalize_email(email)

    if len(email) > MAX_EMAIL_LENGTH or not EMAIL_PATTERN.fullmatch(email):
        raise AuthError(400, "Please enter a valid email address.")
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise AuthError(
            400,
            f"The password needs {MIN_PASSWORD_LENGTH} to "
            f"{MAX_PASSWORD_LENGTH} characters.",
        )

    password_hash = _hash_password(password)

    try:
        with pool.connection() as connection, connection.transaction():
            user = connection.execute(
                """
                INSERT INTO voyage_users (email, password_hash)
                VALUES (%s, %s) RETURNING id, email
                """,
                (email, password_hash),
            ).fetchone()
            token = _create_session(connection, user["id"])
    except UniqueViolation:
        raise AuthError(409, "An account with this email already exists.") from None

    return _public_user(user), token


def _claim_login_attempt(email: str) -> None:
    """Count this try before checking it; a success clears the counter."""
    with pool.connection() as connection, connection.transaction():
        # One login per email at a time, so parallel guesses can't slip past.
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (email,)
        )
        connection.execute(
            """
            DELETE FROM voyage_login_attempts
            WHERE created_at < now() - make_interval(mins => %s)
            """,
            (FAILED_LOGIN_WINDOW_MINUTES,),
        )
        row = connection.execute(
            "SELECT count(*) AS tries FROM voyage_login_attempts WHERE email = %s",
            (email,),
        ).fetchone()
        if row["tries"] >= MAX_FAILED_LOGINS:
            raise AuthError(429, "Too many attempts. Please try again in 15 minutes.")
        connection.execute(
            "INSERT INTO voyage_login_attempts (email) VALUES (%s)", (email,)
        )


def log_in(email: str, password: str) -> tuple[dict[str, str], str]:
    """Check the password. Returns the user and a new session token."""
    email = _normalize_email(email)
    wrong = AuthError(401, "Wrong email or password.")

    if len(email) > MAX_EMAIL_LENGTH or len(password) > MAX_PASSWORD_LENGTH:
        raise wrong

    _claim_login_attempt(email)

    with pool.connection() as connection:
        user = connection.execute(
            "SELECT id, email, password_hash FROM voyage_users WHERE email = %s",
            (email,),
        ).fetchone()

    matches = _password_matches(
        user["password_hash"] if user else _DUMMY_HASH, password
    )
    if not user or not matches:
        raise wrong

    with pool.connection() as connection, connection.transaction():
        connection.execute(
            "DELETE FROM voyage_login_attempts WHERE email = %s", (email,)
        )
        token = _create_session(connection, user["id"])

    return _public_user(user), token


def user_for_token(token: str | None) -> dict[str, str] | None:
    """Return the logged-in user, or None if the session is missing or old."""
    if not token:
        return None

    with pool.connection() as connection:
        row = connection.execute(
            """
            SELECT u.id, u.email
            FROM voyage_sessions s JOIN voyage_users u ON u.id = s.user_id
            WHERE s.token_hash = %s AND s.expires_at > now()
            """,
            (_hash_token(token),),
        ).fetchone()

    return _public_user(row) if row else None


def log_out(token: str | None) -> None:
    if token:
        with pool.connection() as connection:
            connection.execute(
                "DELETE FROM voyage_sessions WHERE token_hash = %s",
                (_hash_token(token),),
            )
