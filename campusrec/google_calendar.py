"""Connect a student's Google Calendar with free/busy access only.

We ask for https://www.googleapis.com/auth/calendar.freebusy ("View your availability in your
calendars"): the narrowest scope that answers "when are they busy?". We never see event titles,
attendees or descriptions, so clashes show as "your Google Calendar".

Setup: create an OAuth client (type "Web application") in Google Cloud Console, add
<CAMPUSREC_APP_URL>/api/google/callback as an authorized redirect URI, and set
CAMPUSREC_GOOGLE_CLIENT_ID / CAMPUSREC_GOOGLE_CLIENT_SECRET.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import sqlite3
from datetime import datetime, timedelta
from urllib.parse import urlencode

import httpx

from . import calendar_sync, config, db

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"
SCOPE = "https://www.googleapis.com/auth/calendar.freebusy"
SOURCE = "google"
BUSY_LABEL = "your Google Calendar"
STATE_MINUTES = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS google_accounts (
    user_id          INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    refresh_token    TEXT NOT NULL,
    access_token     TEXT,
    access_expires   TEXT,
    connected_at     TEXT NOT NULL,
    last_synced_at   TEXT,
    last_error       TEXT
);
CREATE TABLE IF NOT EXISTS google_oauth_states (
    state_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL
);
"""


class GoogleError(RuntimeError):
    pass


def configured() -> bool:
    return bool(config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET)


def redirect_uri() -> str:
    return f"{config.APP_URL}/api/google/callback"


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _client(client: httpx.Client | None) -> httpx.Client:
    return client or httpx.Client(timeout=20, headers={"User-Agent": config.USER_AGENT})


# ---------------------------------------------------------------- connecting

def authorization_url(conn: sqlite3.Connection, user_id: int) -> str:
    """Where to send the student to grant access. The state ties the callback to this user."""
    if not configured():
        raise GoogleError("Google Calendar isn't set up on this server")
    ensure_schema(conn)
    state = secrets.token_urlsafe(24)
    now = db.utcnow()
    with conn:
        conn.execute("DELETE FROM google_oauth_states WHERE expires_at < ?", (db.iso(now),))
        conn.execute("INSERT INTO google_oauth_states VALUES (?, ?, ?)",
                     (_hash(state), user_id, db.iso(now + timedelta(minutes=STATE_MINUTES))))
    return AUTH_URL + "?" + urlencode({
        "client_id": config.GOOGLE_CLIENT_ID,
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",   # we need a refresh token to keep syncing
        "prompt": "consent",        # Google only returns a refresh token on consent
        "state": state,
    })


def finish(conn: sqlite3.Connection, user_id: int, state: str, code: str,
           client: httpx.Client | None = None) -> int:
    """Handle the OAuth callback for the signed-in user. Returns how many busy blocks were imported."""
    ensure_schema(conn)
    row = conn.execute("SELECT user_id FROM google_oauth_states WHERE state_hash = ? AND expires_at > ?",
                       (_hash(state or ""), db.iso(db.utcnow()))).fetchone()
    with conn:
        conn.execute("DELETE FROM google_oauth_states WHERE state_hash = ?", (_hash(state or ""),))
    if row is None or row["user_id"] != user_id:
        raise GoogleError("That Google sign-in link expired or wasn't started from this account; try again")

    c = _client(client)
    r = c.post(TOKEN_URL, data={
        "code": code, "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
        "redirect_uri": redirect_uri(), "grant_type": "authorization_code",
    })
    if r.status_code != 200:
        raise GoogleError(f"Google refused the sign-in ({r.json().get('error', r.status_code)})")
    tok = r.json()
    # With granular consent the student can untick the calendar box; then we have nothing to use.
    if SCOPE not in tok.get("scope", "").split():
        raise GoogleError("Calendar access wasn't granted. Tick the calendar permission when you connect.")
    if not tok.get("refresh_token"):
        raise GoogleError("Google didn't return a refresh token; disconnect CampusRec in your Google account and retry")

    now = db.utcnow()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO google_accounts (user_id, refresh_token, access_token, access_expires, connected_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, tok["refresh_token"], tok["access_token"],
             db.iso(now + timedelta(seconds=int(tok.get("expires_in", 3600)))), db.iso(now)))
    return sync(conn, user_id, client=c)


# ---------------------------------------------------------------- syncing

def _access_token(conn: sqlite3.Connection, user_id: int, c: httpx.Client) -> str:
    acct = conn.execute("SELECT * FROM google_accounts WHERE user_id = ?", (user_id,)).fetchone()
    if acct is None:
        raise GoogleError("Google Calendar isn't connected")
    now = db.utcnow()
    if acct["access_token"] and acct["access_expires"] and \
            datetime.fromisoformat(acct["access_expires"]) > now + timedelta(seconds=60):
        return acct["access_token"]
    r = c.post(TOKEN_URL, data={
        "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
        "refresh_token": acct["refresh_token"], "grant_type": "refresh_token",
    })
    if r.status_code != 200:
        err = r.json().get("error", str(r.status_code))
        if err == "invalid_grant":  # they revoked access in their Google account
            _forget(conn, user_id)
            raise GoogleError("Google access was revoked; connect Google Calendar again")
        raise GoogleError(f"Couldn't refresh Google access ({err})")
    tok = r.json()
    with conn:
        conn.execute("UPDATE google_accounts SET access_token = ?, access_expires = ? WHERE user_id = ?",
                     (tok["access_token"], db.iso(now + timedelta(seconds=int(tok.get("expires_in", 3600)))), user_id))
    return tok["access_token"]


def sync(conn: sqlite3.Connection, user_id: int, client: httpx.Client | None = None,
         days: int = config.HORIZON_DAYS) -> int:
    """Replace this student's Google busy blocks with fresh ones. Returns the number of blocks."""
    c = _client(client)
    now = db.utcnow()
    try:
        token = _access_token(conn, user_id, c)
        r = c.post(FREEBUSY_URL, headers={"Authorization": f"Bearer {token}"}, json={
            "timeMin": (now - timedelta(days=1)).isoformat(),
            "timeMax": (now + timedelta(days=days)).isoformat(),
            "items": [{"id": "primary"}],
        })
        if r.status_code != 200:
            raise GoogleError(f"Google Calendar returned {r.status_code}")
        cal = r.json().get("calendars", {}).get("primary", {})
        if cal.get("errors"):
            raise GoogleError(f"Google Calendar error: {cal['errors'][0].get('reason')}")
        blocks = [{"start": db.iso(datetime.fromisoformat(b["start"].replace("Z", "+00:00"))),
                   "end": db.iso(datetime.fromisoformat(b["end"].replace("Z", "+00:00"))),
                   "summary": BUSY_LABEL} for b in cal.get("busy", [])]
    except GoogleError as exc:
        with conn:
            conn.execute("UPDATE google_accounts SET last_error = ? WHERE user_id = ?", (str(exc), user_id))
        raise
    calendar_sync.save_busy(conn, user_id, blocks, source=SOURCE)
    with conn:
        conn.execute("UPDATE google_accounts SET last_synced_at = ?, last_error = NULL WHERE user_id = ?",
                     (db.iso(now), user_id))
    return len(blocks)


def sync_all(conn: sqlite3.Connection) -> dict:
    ensure_schema(conn)
    done, failed = 0, 0
    for (uid,) in conn.execute("SELECT user_id FROM google_accounts").fetchall():
        try:
            sync(conn, uid)
            done += 1
        except Exception:
            log.exception("google sync failed for user %s", uid)
            failed += 1
    return {"synced": done, "failed": failed}


# ---------------------------------------------------------------- status / disconnect

def status(conn: sqlite3.Connection, user_id: int) -> dict | None:
    ensure_schema(conn)
    row = conn.execute("SELECT connected_at, last_synced_at, last_error FROM google_accounts WHERE user_id = ?",
                       (user_id,)).fetchone()
    if row is None:
        return None
    blocks = conn.execute("SELECT COUNT(*) FROM busy WHERE user_id = ? AND source = ?", (user_id, SOURCE)).fetchone()[0]
    return {**dict(row), "busy_blocks": blocks}


def _forget(conn: sqlite3.Connection, user_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM google_accounts WHERE user_id = ?", (user_id,))
    calendar_sync.save_busy(conn, user_id, [], source=SOURCE)


def disconnect(conn: sqlite3.Connection, user_id: int, client: httpx.Client | None = None) -> None:
    ensure_schema(conn)
    row = conn.execute("SELECT refresh_token FROM google_accounts WHERE user_id = ?", (user_id,)).fetchone()
    if row is not None:
        try:  # best effort: also remove CampusRec from their Google account's connected apps
            _client(client).post(REVOKE_URL, data={"token": row["refresh_token"]})
        except httpx.HTTPError:
            log.warning("could not revoke Google token for user %s", user_id)
    _forget(conn, user_id)
