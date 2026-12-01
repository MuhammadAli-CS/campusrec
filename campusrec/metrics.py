"""Usage numbers you can actually quote: active users, recommendations served, saves and RSVPs,
calendar connections, and Sunday-email opens and clicks.

  python -m campusrec.metrics          # print the report
  GET /api/admin/stats                 # same, for emails listed in CAMPUSREC_ADMIN_EMAILS

Email opens come from a 1-pixel image and are approximate: Gmail and Apple Mail pre-load images
(inflating opens) and some clients block them (deflating). Clicks are the reliable signal.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

from . import auth, config, db

SCHEMA = """
CREATE TABLE IF NOT EXISTS activity (
    day     TEXT NOT NULL,                 -- campus-local YYYY-MM-DD
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind    TEXT NOT NULL,                 -- visit | recs_served | search
    n       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, user_id, kind)
);
CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    auth.ensure_schema(conn)  # the report counts real accounts (ones with a password)
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(digests)")}
    for col, decl in (("token", "TEXT"), ("opened_at", "TEXT"), ("clicked_at", "TEXT"), ("clicks", "INTEGER DEFAULT 0")):
        if col not in cols:
            conn.execute(f"ALTER TABLE digests ADD COLUMN {col} {decl}")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_digests_token ON digests(token) WHERE token IS NOT NULL")
    if "last_seen_at" not in {r[1] for r in conn.execute("PRAGMA table_info(users)")}:
        conn.execute("ALTER TABLE users ADD COLUMN last_seen_at TEXT")
    conn.commit()


def _today(now: datetime | None = None) -> str:
    return (now or db.utcnow()).astimezone(ZoneInfo(config.CAMPUS_TZ)).strftime("%Y-%m-%d")


def bump(conn: sqlite3.Connection, user_id: int, kind: str, n: int = 1, now: datetime | None = None) -> None:
    with conn:
        conn.execute("INSERT INTO activity (day, user_id, kind, n) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT(day, user_id, kind) DO UPDATE SET n = n + excluded.n",
                     (_today(now), user_id, kind, n))


def visit(conn: sqlite3.Connection, user_id: int, now: datetime | None = None) -> None:
    """Mark the user active today (once per day) and keep last_seen_at fresh."""
    now = now or db.utcnow()
    with conn:
        conn.execute("INSERT OR IGNORE INTO activity (day, user_id, kind, n) VALUES (?, ?, 'visit', 1)",
                     (_today(now), user_id))
        conn.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (db.iso(now), user_id))


# ---------------------------------------------------------------- email tracking

def _secret(conn: sqlite3.Connection) -> bytes:
    """Server-side key for signing tracked links, created once and kept in the database."""
    row = conn.execute("SELECT value FROM app_settings WHERE key = 'link_secret'").fetchone()
    if row:
        return bytes.fromhex(row[0])
    key = secrets.token_bytes(32)
    with conn:
        conn.execute("INSERT OR IGNORE INTO app_settings VALUES ('link_secret', ?)", (key.hex(),))
    return bytes.fromhex(conn.execute("SELECT value FROM app_settings WHERE key = 'link_secret'").fetchone()[0])


def _sign(conn: sqlite3.Connection, token: str, url: str) -> str:
    return hmac.new(_secret(conn), f"{token}|{url}".encode(), hashlib.sha256).hexdigest()[:20]


def new_digest_token() -> str:
    return secrets.token_urlsafe(16)


def open_pixel_url(token: str) -> str:
    return f"{config.APP_URL}/d/{token}/o.gif"


def tracked_link(conn: sqlite3.Connection, token: str, url: str) -> str:
    """Wrap a link so a click is counted, then redirect. Signed, so it can't be used as an open redirect."""
    return f"{config.APP_URL}/d/{token}/c?" + urlencode({"u": url, "s": _sign(conn, token, url)})


def record_open(conn: sqlite3.Connection, token: str) -> None:
    with conn:
        conn.execute("UPDATE digests SET opened_at = COALESCE(opened_at, ?) WHERE token = ?", (db.iso(db.utcnow()), token))


def record_click(conn: sqlite3.Connection, token: str, url: str, sig: str) -> str | None:
    """Count the click and return where to send them, or None if the link wasn't one we signed."""
    if urlparse(url).scheme not in ("http", "https") or not hmac.compare_digest(sig, _sign(conn, token, url)):
        return None
    now = db.iso(db.utcnow())
    with conn:
        conn.execute("UPDATE digests SET clicks = COALESCE(clicks, 0) + 1, clicked_at = COALESCE(clicked_at, ?), "
                     "opened_at = COALESCE(opened_at, ?) WHERE token = ?", (now, now, token))
    return url


# ---------------------------------------------------------------- report

def report(conn: sqlite3.Connection, now: datetime | None = None) -> dict:
    now = now or db.utcnow()
    d7, d30 = _today(now - timedelta(days=6)), _today(now - timedelta(days=29))
    one = lambda sql, *p: conn.execute(sql, p).fetchone()[0] or 0  # noqa: E731
    sent = one("SELECT COUNT(*) FROM digests")
    opened = one("SELECT COUNT(*) FROM digests WHERE opened_at IS NOT NULL")
    clicked = one("SELECT COUNT(*) FROM digests WHERE clicks > 0")
    feedback = {r[0]: r[1] for r in conn.execute("SELECT kind, COUNT(*) FROM feedback GROUP BY kind")}
    has_google = conn.execute("SELECT name FROM sqlite_master WHERE name = 'google_accounts'").fetchone()
    return {
        "users": {
            "total": one("SELECT COUNT(*) FROM users WHERE password_hash IS NOT NULL"),
            "new_7d": one("SELECT COUNT(*) FROM users WHERE password_hash IS NOT NULL AND created_at >= ?",
                          db.iso(now - timedelta(days=7))),
            "active_7d": one("SELECT COUNT(DISTINCT user_id) FROM activity WHERE kind = 'visit' AND day >= ?", d7),
            "active_30d": one("SELECT COUNT(DISTINCT user_id) FROM activity WHERE kind = 'visit' AND day >= ?", d30),
            # came back on at least 2 different days in the last 30
            "returning_30d": one("SELECT COUNT(*) FROM (SELECT user_id FROM activity WHERE kind = 'visit' AND day >= ? "
                                 "GROUP BY user_id HAVING COUNT(*) >= 2)", d30),
        },
        "engagement": {
            "recommendations_served_7d": one("SELECT SUM(n) FROM activity WHERE kind = 'recs_served' AND day >= ?", d7),
            "recommendations_served_total": one("SELECT SUM(n) FROM activity WHERE kind = 'recs_served'"),
            "searches_total": one("SELECT SUM(n) FROM activity WHERE kind = 'search'"),
            "saved": feedback.get("interested", 0), "going": feedback.get("going", 0),
            "went": feedback.get("attended", 0), "hidden": feedback.get("dismissed", 0),
            "users_who_saved_or_rsvped": one("SELECT COUNT(DISTINCT user_id) FROM feedback WHERE kind IN ('interested', 'going', 'attended')"),
        },
        "setup": {
            "google_calendar_connected": one("SELECT COUNT(*) FROM google_accounts") if has_google else 0,
            "ical_link_connected": one("SELECT COUNT(*) FROM users WHERE calendar_url IS NOT NULL AND calendar_url != ''"),
            "sunday_email_on": one("SELECT COUNT(*) FROM users WHERE digest_enabled = 1 AND email IS NOT NULL"),
            "club_emails_processed": one("SELECT COUNT(*) FROM email_messages"),
        },
        "sunday_email": {
            "sent": sent, "opened": opened, "clicked": clicked,
            "open_rate": round(opened / sent, 3) if sent else None,
            "click_rate": round(clicked / sent, 3) if sent else None,
        },
        "as_of": db.iso(now),
    }


def format_report(r: dict) -> str:
    pct = lambda x: "n/a" if x is None else f"{x:.0%}"  # noqa: E731
    u, e, s, m = r["users"], r["engagement"], r["setup"], r["sunday_email"]
    return "\n".join([
        f"CampusRec usage as of {r['as_of']}",
        "",
        f"Users            {u['total']} total, {u['new_7d']} new this week",
        f"Active           {u['active_7d']} in the last 7 days, {u['active_30d']} in the last 30, "
        f"{u['returning_30d']} came back on 2+ days",
        f"Recommendations  {e['recommendations_served_7d']:,} served this week, {e['recommendations_served_total']:,} total",
        f"Actions          {e['saved']} saved, {e['going']} going, {e['went']} went, {e['hidden']} hidden "
        f"({e['users_who_saved_or_rsvped']} users saved or RSVP'd); {e['searches_total']} searches",
        f"Set up           {s['google_calendar_connected']} Google Calendar, {s['ical_link_connected']} iCal links, "
        f"{s['sunday_email_on']} on the Sunday email, {s['club_emails_processed']} club emails processed",
        f"Sunday email     {m['sent']} sent, opened {pct(m['open_rate'])} (approximate), clicked {pct(m['click_rate'])}",
    ])


if __name__ == "__main__":
    c = db.connect()
    ensure_schema(c)
    print(format_report(report(c)))
    sys.exit(0)
