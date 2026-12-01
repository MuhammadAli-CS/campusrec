"""Email + password accounts with cookie sessions. Standard library only.

Passwords are hashed with scrypt; session tokens are random, stored hashed, and expire.
Google sign-in (which works with Cornell accounts) would slot in here later as a second
way to create or find a user by email.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from datetime import timedelta

from . import db

SESSION_DAYS = 30
MIN_PASSWORD = 8
LOGIN_ATTEMPTS = 8          # per email, per LOGIN_WINDOW seconds
LOGIN_WINDOW = 15 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS password_resets (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at    TEXT
);
"""

RESET_MINUTES = 60
RESET_REQUESTS = 3          # per email, per LOGIN_WINDOW


class AuthError(ValueError):
    pass


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    if "password_hash" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN password_hash TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email) WHERE email IS NOT NULL")
    conn.commit()


# ---------------------------------------------------------------- passwords

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, salt_hex, digest_hex = stored.split("$")
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(digest.hex(), digest_hex)


def normalize_email(email: str) -> str:
    email = email.strip().lower()
    if "@" not in email or " " in email or len(email) > 200:
        raise AuthError("That doesn't look like an email address")
    return email


# ---------------------------------------------------------------- rate limiting

_attempts: dict[str, deque] = defaultdict(deque)


def _check_rate(key: str, limit: int = LOGIN_ATTEMPTS) -> None:
    now = time.monotonic()
    q = _attempts[key]
    while q and q[0] < now - LOGIN_WINDOW:
        q.popleft()
    if len(q) >= limit:
        raise AuthError("Too many attempts; try again in a few minutes")
    q.append(now)


# ---------------------------------------------------------------- accounts

def signup(conn: sqlite3.Connection, email: str, password: str, name: str, interests: str = "") -> int:
    email = normalize_email(email)
    if len(password) < MIN_PASSWORD:
        raise AuthError(f"Password must be at least {MIN_PASSWORD} characters")
    name = name.strip() or email.split("@")[0]
    if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise AuthError("An account with that email already exists; sign in instead")
    with conn:
        cur = conn.execute(
            "INSERT INTO users (name, interests, created_at, inbox_token, email, password_hash) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (name[:80], interests.strip()[:2000], db.iso(db.utcnow()), db.new_inbox_token(), email,
             hash_password(password)),
        )
    return cur.lastrowid


def login(conn: sqlite3.Connection, email: str, password: str) -> int:
    email = normalize_email(email)
    _check_rate(email)
    row = conn.execute("SELECT id, password_hash FROM users WHERE email = ?", (email,)).fetchone()
    # Same error either way, so the form doesn't reveal which emails have accounts.
    if row is None or not verify_password(password, row["password_hash"]):
        raise AuthError("Wrong email or password")
    return row["id"]


def change_password(conn: sqlite3.Connection, user_id: int, current: str, new: str) -> None:
    row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not verify_password(current, row["password_hash"]):
        raise AuthError("Current password is wrong")
    if len(new) < MIN_PASSWORD:
        raise AuthError(f"Password must be at least {MIN_PASSWORD} characters")
    with conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new), user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))  # log out other devices


# ---------------------------------------------------------------- password reset

def request_password_reset(conn: sqlite3.Connection, email: str) -> str | None:
    """Create a one-hour reset token for this email, or None if no account has it.
    Callers must respond identically either way so the form doesn't reveal which emails exist."""
    email = normalize_email(email)
    _check_rate(f"reset:{email}", RESET_REQUESTS)
    row = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    if row is None:
        return None
    token = secrets.token_urlsafe(32)
    now = db.utcnow()
    with conn:
        conn.execute("DELETE FROM password_resets WHERE expires_at < ?", (db.iso(now),))
        conn.execute("INSERT INTO password_resets (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                     (_token_hash(token), row["id"], db.iso(now), db.iso(now + timedelta(minutes=RESET_MINUTES))))
    return token


def reset_password(conn: sqlite3.Connection, token: str, new: str) -> int:
    """Set a new password from a reset token; returns the user id. Tokens are single-use."""
    if len(new) < MIN_PASSWORD:
        raise AuthError(f"Password must be at least {MIN_PASSWORD} characters")
    now = db.utcnow()
    row = conn.execute(
        "SELECT user_id FROM password_resets WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
        (_token_hash(token or ""), db.iso(now))).fetchone()
    if row is None:
        raise AuthError("That reset link is invalid or has expired; request a new one")
    with conn:
        conn.execute("UPDATE password_resets SET used_at = ? WHERE token_hash = ?", (db.iso(now), _token_hash(token)))
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new), row["user_id"]))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["user_id"],))  # whoever had the old password is out
    return row["user_id"]


# ---------------------------------------------------------------- deleting an account

def delete_account(conn: sqlite3.Connection, user_id: int) -> None:
    """Remove the user and everything that's theirs. Most tables cascade; the special case is events
    pulled from emails they forwarded. Those are shown only to their recipients, and an email event
    with no recipients counts as public, so it has to go rather than quietly become visible to everyone."""
    from . import google_calendar  # local import: google_calendar doesn't need auth

    google_calendar.disconnect(conn, user_id)  # also revokes access at Google
    with conn:
        conn.execute(
            "DELETE FROM events WHERE source = 'email' "
            "AND id IN (SELECT event_id FROM event_recipients WHERE user_id = ?) "
            "AND id NOT IN (SELECT event_id FROM event_recipients WHERE user_id != ?)", (user_id, user_id))
        conn.execute("DELETE FROM email_messages WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))  # cascades to feedback, busy, sessions, ...
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'event_vectors'").fetchone():
            conn.execute("DELETE FROM event_vectors WHERE event_id NOT IN (SELECT id FROM events)")


# ---------------------------------------------------------------- sessions

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(conn: sqlite3.Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = db.utcnow()
    with conn:
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                     (_token_hash(token), user_id, db.iso(now), db.iso(now + timedelta(days=SESSION_DAYS))))
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (db.iso(now),))
    return token


def user_for_session(conn: sqlite3.Connection, token: str | None) -> sqlite3.Row | None:
    if not token:
        return None
    row = conn.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > ?",
        (_token_hash(token), db.iso(db.utcnow())),
    ).fetchone()
    return row


def delete_session(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        with conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
