"""Background jobs inside the web process: re-ingest every few hours, send digests when due.

Good enough for one server. If this ever runs on several, move these to a real job runner.
"""
from __future__ import annotations

import logging
import threading
import time

from . import calendar_sync, config, db, digest, google_calendar, ingest

log = logging.getLogger(__name__)

_thread: threading.Thread | None = None
_stop = threading.Event()
state = {"last_ingest": None, "last_digest_check": None, "ingest_error": None}


def _loop() -> None:
    next_ingest = 0.0  # ingest right away on startup if the data is stale
    conn = db.connect()
    last = conn.execute("SELECT MAX(ran_at) FROM ingest_runs").fetchone()[0]
    if last:
        age = (db.utcnow() - db.datetime.fromisoformat(last)).total_seconds()
        next_ingest = time.monotonic() + max(0.0, config.INGEST_EVERY_HOURS * 3600 - age)
    conn.close()

    while not _stop.is_set():
        now = time.monotonic()
        if now >= next_ingest:
            conn = db.connect()
            try:
                result = ingest.run(conn)
                state["last_ingest"] = db.iso(db.utcnow())
                state["ingest_error"] = None
                log.info("scheduled ingest: %s", result)
                # Students' calendars change too; refresh their busy times on the same cadence.
                log.info("calendar resync: ical %s, google %s",
                         calendar_sync.resync_all(conn), google_calendar.sync_all(conn))
            except Exception as exc:
                state["ingest_error"] = str(exc)
                log.exception("scheduled ingest failed")
            finally:
                conn.close()
            next_ingest = time.monotonic() + config.INGEST_EVERY_HOURS * 3600

        conn = db.connect()
        try:
            sent = digest.send_due(conn)
            state["last_digest_check"] = db.iso(db.utcnow())
            if sent:
                log.info("digests: %s", sent)
        except Exception:
            log.exception("digest check failed")
        finally:
            conn.close()

        _stop.wait(min(900, max(30, next_ingest - time.monotonic())))


def start() -> None:
    global _thread
    if _thread is not None or not config.SCHEDULER_ENABLED:
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="campusrec-scheduler", daemon=True)
    _thread.start()


def stop() -> None:
    global _thread
    _stop.set()
    _thread = None
