import json
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          TEXT PRIMARY KEY,          -- "<source>:<source_id>"
    source      TEXT NOT NULL,
    title       TEXT NOT NULL,
    description TEXT DEFAULT '',
    start       TEXT NOT NULL,             -- ISO 8601, UTC
    end         TEXT NOT NULL,
    all_day     INTEGER DEFAULT 0,
    location    TEXT,
    organizer   TEXT,
    categories  TEXT DEFAULT '[]',         -- JSON list of strings, as the source tagged it
    topics      TEXT DEFAULT '[]',         -- JSON list from taxonomy.TOPICS
    url         TEXT,
    image_url   TEXT,
    is_free     INTEGER,                   -- NULL = unknown
    is_private  INTEGER DEFAULT 0,         -- members-only club events
    popularity  REAL DEFAULT 0,
    dedupe_key  TEXT,
    updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_start ON events(start);
CREATE INDEX IF NOT EXISTS idx_events_dedupe ON events(dedupe_key);

CREATE TABLE IF NOT EXISTS users (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    interests    TEXT DEFAULT '',
    calendar_url TEXT,
    created_at   TEXT,
    inbox_token  TEXT,
    email        TEXT,
    digest_enabled INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS feedback (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_id   TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('interested', 'going', 'attended', 'dismissed')),
    created_at TEXT,
    PRIMARY KEY (user_id, event_id)
);

CREATE TABLE IF NOT EXISTS busy (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    start   TEXT NOT NULL,
    end     TEXT NOT NULL,
    summary TEXT,
    source  TEXT DEFAULT 'ical'            -- ical | google
);
CREATE INDEX IF NOT EXISTS idx_busy_user ON busy(user_id, start);

-- Announcement emails we've processed (club listservs forwarded by students, or a shared inbox).
CREATE TABLE IF NOT EXISTS email_messages (
    message_id  TEXT PRIMARY KEY,
    user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- who forwarded it, if anyone
    received_at TEXT,
    sent_at     TEXT,
    from_addr   TEXT,
    list_name   TEXT,
    subject     TEXT,
    extractor   TEXT,
    status      TEXT,                      -- ok | no_events | error
    events      INTEGER DEFAULT 0,
    error       TEXT
);

-- Email-derived events are only shown to the students who received them.
-- Events with no rows here (e.g. from the shared inbox) are visible to everyone.
CREATE TABLE IF NOT EXISTS event_recipients (
    event_id TEXT NOT NULL,
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (event_id, user_id)
);

CREATE TABLE IF NOT EXISTS digests (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    sent_at TEXT NOT NULL,
    picks   INTEGER
);

CREATE TABLE IF NOT EXISTS ingest_runs (
    source TEXT NOT NULL,
    ran_at TEXT NOT NULL,
    count  INTEGER,
    error  TEXT
);
"""

EVENT_COLUMNS = (
    "id", "source", "title", "description", "start", "end", "all_day", "location",
    "organizer", "categories", "topics", "url", "image_url", "is_free", "is_private",
    "popularity", "dedupe_key", "updated_at",
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    """Canonical storage format: UTC, second precision, so strings sort chronologically."""
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    # FastAPI may open a connection in one worker thread (the get_conn dependency) and use it in
    # another; that's fine since each request gets its own connection, but sqlite3 checks by default.
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    event_cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    if "topics" not in event_cols:
        conn.execute("ALTER TABLE events ADD COLUMN topics TEXT DEFAULT '[]'")
        _backfill_topics(conn)
    if "source" not in {r[1] for r in conn.execute("PRAGMA table_info(busy)")}:
        conn.execute("ALTER TABLE busy ADD COLUMN source TEXT DEFAULT 'ical'")
    user_cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    if "inbox_token" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN inbox_token TEXT")
    if "email" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
        conn.execute("ALTER TABLE users ADD COLUMN digest_enabled INTEGER DEFAULT 0")
    for (uid,) in conn.execute("SELECT id FROM users WHERE inbox_token IS NULL").fetchall():
        conn.execute("UPDATE users SET inbox_token = ? WHERE id = ?", (new_inbox_token(), uid))
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_inbox ON users(inbox_token)")
    conn.commit()


def _backfill_topics(conn: sqlite3.Connection) -> None:
    from .taxonomy import classify  # local import: taxonomy has no DB dependency

    rows = conn.execute("SELECT id, title, categories, description, organizer FROM events").fetchall()
    conn.executemany(
        "UPDATE events SET topics = ? WHERE id = ?",
        [(json.dumps(classify(r["title"], json.loads(r["categories"] or "[]"), r["description"] or "",
                              r["organizer"] or "")), r["id"]) for r in rows],
    )


def new_inbox_token() -> str:
    return secrets.token_hex(5)


def visible_to(user_id: int | None) -> tuple[str, tuple]:
    """SQL filter (on table `events`) hiding email events that were sent to other students."""
    clause = ("(source != 'email' OR id NOT IN (SELECT event_id FROM event_recipients)"
              + (" OR id IN (SELECT event_id FROM event_recipients WHERE user_id = ?))" if user_id else ")"))
    return clause, ((user_id,) if user_id else ())


def upsert_events(conn: sqlite3.Connection, events: list[dict]) -> None:
    from .taxonomy import classify

    now = iso(utcnow())
    rows = []
    for e in events:
        topics = e.get("topics") or classify(e["title"], e.get("categories", []),
                                             e.get("description") or "", e.get("organizer") or "")
        row = {**e, "categories": json.dumps(e.get("categories", [])), "topics": json.dumps(topics),
               "updated_at": now}
        rows.append(tuple(row.get(c) for c in EVENT_COLUMNS))
    placeholders = ", ".join("?" for _ in EVENT_COLUMNS)
    conn.executemany(
        f"INSERT OR REPLACE INTO events ({', '.join(EVENT_COLUMNS)}) VALUES ({placeholders})", rows
    )


def row_to_event(row: sqlite3.Row) -> dict:
    e = dict(row)
    e["categories"] = json.loads(e.get("categories") or "[]")
    e["topics"] = json.loads(e.get("topics") or "[]")
    e["all_day"] = bool(e["all_day"])
    e["is_private"] = bool(e["is_private"])
    if e.get("is_free") is not None:
        e["is_free"] = bool(e["is_free"])
    return e
