"""Import a student's busy times from an iCalendar feed.

For Google Calendar: Settings -> (your calendar) -> Integrate calendar -> "Secret address in iCal format".
Outlook and Apple calendars publish the same kind of .ics link. Only start/end/summary are kept.
"""
import sqlite3
from datetime import timedelta
from urllib.parse import urlparse

import httpx

from . import config, db, ics


class CalendarError(ValueError):
    pass


def fetch_ics(url: str) -> str:
    url = url.strip()
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    if urlparse(url).scheme not in ("http", "https"):
        raise CalendarError("Calendar link must be an http(s) or webcal:// URL")
    try:
        r = httpx.get(url, headers={"User-Agent": config.USER_AGENT},
                      timeout=config.HTTP_TIMEOUT, follow_redirects=True)
        r.raise_for_status()
    except httpx.HTTPError as exc:
        raise CalendarError(f"Could not download calendar: {exc}") from exc
    if "BEGIN:VCALENDAR" not in r.text[:2000]:
        raise CalendarError("That link did not return an iCalendar (.ics) file")
    return r.text


def busy_blocks(ics_text: str, days: int = config.HORIZON_DAYS) -> list[dict]:
    now = db.utcnow()
    blocks = []
    for occ in ics.expand(ics.parse(ics_text), now - timedelta(days=1), now + timedelta(days=days)):
        # All-day items (birthdays, holidays) and "free" events don't block time.
        if occ.all_day or occ.event.text("TRANSP").upper() == "TRANSPARENT":
            continue
        if occ.end <= occ.start:
            continue
        blocks.append({"start": db.iso(occ.start), "end": db.iso(occ.end), "summary": occ.summary or "Busy"})
    return blocks


def save_busy(conn: sqlite3.Connection, user_id: int, blocks: list[dict]) -> None:
    with conn:
        conn.execute("DELETE FROM busy WHERE user_id = ?", (user_id,))
        conn.executemany(
            "INSERT INTO busy (user_id, start, end, summary) VALUES (?, ?, ?, ?)",
            [(user_id, b["start"], b["end"], b["summary"]) for b in blocks],
        )
