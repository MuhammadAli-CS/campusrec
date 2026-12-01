"""Import a student's busy times from an iCalendar feed.

For Google Calendar: Settings -> (your calendar) -> Integrate calendar -> "Secret address in iCal format".
Outlook and Apple calendars publish the same kind of .ics link. Only start/end/summary are kept.

The server downloads whatever link a student pastes, so fetch_ics refuses anything that resolves
to a private, loopback or link-local address (at every redirect hop). Otherwise a pasted
http://169.254.169.254/... or http://localhost:... could read cloud metadata or internal services.
"""
import ipaddress
import logging
import socket
import sqlite3
from datetime import timedelta
from urllib.parse import urljoin, urlparse

import httpx

from . import config, db, ics

log = logging.getLogger(__name__)

MAX_REDIRECTS = 5
MAX_BYTES = 10 * 1024 * 1024


class CalendarError(ValueError):
    pass


def _resolve(host: str) -> list[str]:
    return list({info[4][0] for info in socket.getaddrinfo(host, None)})


def check_public_url(url: str) -> None:
    """Raise CalendarError unless every address the URL's host resolves to is public."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise CalendarError("Calendar link must be an http(s) or webcal:// URL")
    host = parsed.hostname
    if not host:
        raise CalendarError("That calendar link has no host")
    try:
        addresses = _resolve(host)
    except socket.gaierror as exc:
        raise CalendarError(f"Couldn't find {host}") from exc
    for addr in addresses:
        ip = ipaddress.ip_address(addr.split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise CalendarError("That calendar link points to a private network address")


def fetch_ics(url: str) -> str:
    url = url.strip()
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    headers = {"User-Agent": config.USER_AGENT}
    try:
        with httpx.Client(timeout=config.HTTP_TIMEOUT, follow_redirects=False, headers=headers) as client:
            for _ in range(MAX_REDIRECTS + 1):
                check_public_url(url)
                with client.stream("GET", url) as r:
                    if r.is_redirect:
                        url = urljoin(url, r.headers["location"])
                        continue
                    r.raise_for_status()
                    body = bytearray()
                    for chunk in r.iter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise CalendarError("That calendar is too large to import")
                    text = body.decode(r.encoding or "utf-8", errors="replace")
                    break
            else:
                raise CalendarError("Too many redirects")
    except httpx.HTTPError as exc:
        raise CalendarError(f"Could not download calendar: {exc}") from exc
    if "BEGIN:VCALENDAR" not in text[:2000]:
        raise CalendarError("That link did not return an iCalendar (.ics) file")
    return text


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


def save_busy(conn: sqlite3.Connection, user_id: int, blocks: list[dict], source: str = "ical") -> None:
    """Replace this user's busy blocks from one source (an iCal link, Google Calendar, ...)."""
    with conn:
        conn.execute("DELETE FROM busy WHERE user_id = ? AND source = ?", (user_id, source))
        conn.executemany(
            "INSERT INTO busy (user_id, start, end, summary, source) VALUES (?, ?, ?, ?, ?)",
            [(user_id, b["start"], b["end"], b["summary"], source) for b in blocks],
        )


def resync_all(conn: sqlite3.Connection) -> dict:
    """Re-download every saved iCal link so new classes and changes show up."""
    done, failed = 0, 0
    for row in conn.execute("SELECT id, calendar_url FROM users WHERE calendar_url IS NOT NULL AND calendar_url != ''").fetchall():
        try:
            save_busy(conn, row["id"], busy_blocks(fetch_ics(row["calendar_url"])))
            done += 1
        except CalendarError as exc:
            log.warning("calendar resync failed for user %s: %s", row["id"], exc)
            failed += 1
    return {"synced": done, "failed": failed}
