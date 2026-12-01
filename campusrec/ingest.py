"""Pull every source into the local database. Run: python -m campusrec.ingest"""
import logging
import sqlite3
import time

import httpx

from . import config, db, embeddings
from .sources import campusgroups, localist

log = logging.getLogger(__name__)

SOURCES = {
    localist.SOURCE: (localist.fetch, localist.normalize),
    campusgroups.SOURCE: (campusgroups.fetch, campusgroups.normalize),
}
# When the same event is cross-posted, keep the copy from the earlier source (Localist has locations).
PRIORITY = [localist.SOURCE, campusgroups.SOURCE, "email"]


def ingest_source(conn: sqlite3.Connection, client: httpx.Client, name: str) -> int:
    fetch, normalize = SOURCES[name]
    now = db.utcnow()
    events = normalize(fetch(client), now)
    with conn:
        db.upsert_events(conn, events)
        # Upcoming/ongoing events that vanished from the feed were cancelled or moved. Past ones stay for history.
        ids = [e["id"] for e in events]
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS fresh_ids (id TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM fresh_ids")
        conn.executemany("INSERT OR IGNORE INTO fresh_ids VALUES (?)", [(i,) for i in ids])
        conn.execute(
            "DELETE FROM events WHERE source = ? AND end > ? AND id NOT IN (SELECT id FROM fresh_ids)",
            (name, db.iso(now)),
        )
    return len(events)


def drop_cross_posted_duplicates(conn: sqlite3.Connection) -> int:
    removed = 0
    with conn:
        for i, keep in enumerate(PRIORITY):
            for lower in PRIORITY[i + 1:]:
                cur = conn.execute(
                    "DELETE FROM events WHERE source = ? AND dedupe_key IN "
                    "(SELECT dedupe_key FROM events WHERE source = ?) "
                    "AND id NOT IN (SELECT event_id FROM feedback)",
                    (lower, keep),
                )
                removed += cur.rowcount
    return removed


def run(conn: sqlite3.Connection | None = None, sources: list[str] | None = None) -> dict:
    conn = conn or db.connect()
    results: dict = {}
    headers = {"User-Agent": config.USER_AGENT}
    with httpx.Client(headers=headers, timeout=config.HTTP_TIMEOUT, follow_redirects=True) as client:
        for name in sources or list(SOURCES):
            try:
                started = time.perf_counter()
                count = ingest_source(conn, client, name)
                results[name] = {"count": count, "seconds": round(time.perf_counter() - started, 1)}
                error = None
            except Exception as exc:  # one broken source shouldn't block the others
                log.exception("ingest failed for %s", name)
                results[name] = {"error": str(exc)}
                count, error = None, str(exc)
            with conn:
                conn.execute("INSERT INTO ingest_runs VALUES (?, ?, ?, ?)",
                             (name, db.iso(db.utcnow()), count, error))
    results["duplicates_removed"] = drop_cross_posted_duplicates(conn)
    # Embed new events now so the first recommendation request after an ingest isn't slow.
    upcoming = [db.row_to_event(r) for r in conn.execute("SELECT * FROM events WHERE end > ?", (db.iso(db.utcnow()),))]
    results["embedded"] = embeddings.warm_cache(conn, upcoming)
    return results


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(run())
