"""Club announcement emails -> events.

Three ways mail gets here, all ending in process():
  * POST /api/inbound/email      raw MIME from an email webhook (Cloudflare Email Workers, Mailgun, ...)
  * python -m campusrec.emails imap     poll a dedicated inbox (e.g. a Gmail account with an app password)
  * python -m campusrec.emails import   .eml files or an .mbox export (Google Takeout)

Students forward their club listservs to  events+<their token>@<domain>  (a Gmail filter does it
automatically). The +token tells us who received the email, and those events are shown only to them.
"""
from __future__ import annotations

import argparse
import email
import hashlib
import imaplib
import logging
import mailbox
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from . import config, db, ics
from .extract import Extractor, ExtractionError, default_extractor
from .sources import dedupe_key

log = logging.getLogger(__name__)
SOURCE = "email"


@dataclass
class ParsedEmail:
    message_id: str
    subject: str
    from_name: str
    from_addr: str
    list_name: str
    sent_at: datetime
    body: str
    recipients: list[str] = field(default_factory=list)


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0
        self.href: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "a":
            self.href = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.skip = max(0, self.skip - 1)
        elif tag == "a":
            # Keep link targets: RSVP and Zoom links are often only in the href.
            if self.href and self.href.startswith("http"):
                self.parts.append(f" <{self.href}>")
            self.href = None

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _TextExtractor()
    p.feed(html)
    text = "".join(p.parts)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _looks_like_mime(text: str) -> bool:
    head = text.lstrip().split("\n\n", 1)[0]
    return bool(re.search(r"^(from|subject|date|message-id|received|mime-version):", head, re.I | re.M))


def message_from_text(text: str, now: datetime | None = None) -> EmailMessage:
    """Wrap a pasted announcement (no headers) as an email; pass full MIME through."""
    if _looks_like_mime(text):
        return email.message_from_string(text.lstrip(), policy=policy.default)
    msg = EmailMessage()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "Pasted announcement")
    msg["Subject"] = first[:200]
    msg["Date"] = (now or db.utcnow()).strftime("%a, %d %b %Y %H:%M:%S +0000")
    msg.set_content(text)
    return msg


def parse_email(raw: bytes | str | EmailMessage) -> ParsedEmail:
    if isinstance(raw, EmailMessage):
        outer = raw
    elif isinstance(raw, bytes):
        outer = email.message_from_bytes(raw, policy=policy.default)
    else:
        outer = message_from_text(raw)

    recipients = [addr.lower() for _, addr in getaddresses(
        [str(v) for h in ("To", "Cc", "Delivered-To", "X-Original-To", "X-Forwarded-To")
         for v in outer.get_all(h, [])]) if addr]

    # "Forward as attachment" puts the real announcement in a message/rfc822 part.
    msg = outer
    for part in outer.walk():
        if part.get_content_type() == "message/rfc822":
            inner = part.get_payload()
            msg = inner[0] if isinstance(inner, list) else inner
            break

    body_part = msg.get_body(preferencelist=("plain", "html"))
    body = ""
    if body_part is not None:
        content = body_part.get_content()
        body = html_to_text(content) if body_part.get_content_type() == "text/html" else content
    body = body.replace("\r\n", "\n").strip()

    from_name, from_addr = parseaddr(str(msg.get("From", "")))
    list_id = str(msg.get("List-Id", "") or outer.get("List-Id", ""))
    list_name = parseaddr(list_id)[0] or list_id.strip("<> ").split(".")[0]

    try:
        sent_at = parsedate_to_datetime(str(msg["Date"])) if msg["Date"] else db.utcnow()
        if sent_at.tzinfo is None:
            sent_at = sent_at.replace(tzinfo=ics.get_tz(config.CAMPUS_TZ))
    except (TypeError, ValueError):
        sent_at = db.utcnow()

    message_id = str(msg.get("Message-ID") or outer.get("Message-ID") or "").strip()
    if not message_id:
        message_id = "sha1:" + hashlib.sha1(f"{msg.get('Subject')}|{body}".encode()).hexdigest()

    return ParsedEmail(
        message_id=message_id,
        subject=str(msg.get("Subject", "") or "").strip(),
        from_name=from_name.strip(),
        from_addr=from_addr.lower(),
        list_name=list_name.strip(),
        sent_at=sent_at,
        body=body,
        recipients=recipients,
    )


def user_for_recipients(conn: sqlite3.Connection, recipients: list[str]) -> int | None:
    for addr in recipients:
        local = addr.split("@", 1)[0]
        if "+" in local:
            row = conn.execute("SELECT id FROM users WHERE inbox_token = ?", (local.split("+", 1)[1],)).fetchone()
            if row:
                return row["id"]
    return None


def to_events(parsed: ParsedEmail, items: list[dict], now: datetime) -> list[dict]:
    tz = ics.get_tz(config.CAMPUS_TZ)
    msg_hash = hashlib.sha1(parsed.message_id.encode()).hexdigest()[:12]
    events = []
    for i, item in enumerate(items):
        try:
            start = datetime.fromisoformat(item["start"].strip()[:16]).replace(tzinfo=tz)
        except (KeyError, ValueError, AttributeError):
            log.info("skipping event with unparseable start %r", item.get("start"))
            continue
        all_day = bool(item.get("all_day"))
        end = None
        if item.get("end"):
            try:
                end = datetime.fromisoformat(item["end"].strip()[:16]).replace(tzinfo=tz)
            except ValueError:
                end = None
        if end is None or end <= start:
            end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
        if end < now:
            continue

        title = (item.get("title") or parsed.subject or "Untitled event").strip()[:300]
        categories = [c.strip() for c in item.get("categories") or [] if c.strip()]
        if item.get("free_food"):
            categories.append("free food")
        start_iso = db.iso(start)
        events.append({
            "id": f"{SOURCE}:{msg_hash}-{i}",
            "source": SOURCE,
            "title": title,
            "description": (item.get("description") or "").strip(),
            "start": start_iso,
            "end": db.iso(end),
            "all_day": int(all_day),
            "location": (item.get("location") or "").strip() or None,
            "organizer": (item.get("organizer") or parsed.list_name or parsed.from_name or "").strip() or None,
            "categories": sorted(set(categories)),
            "url": (item.get("rsvp_url") or "").strip() or None,
            "image_url": None,
            "is_free": 1 if item.get("is_free") or item.get("free_food") else None,
            "is_private": 0,
            "popularity": 0.0,
            "dedupe_key": dedupe_key(title, start_iso),
        })
    return events


def process(conn: sqlite3.Connection, raw: bytes | str | EmailMessage, extractor: Extractor | None = None,
            user_id: int | None = None, now: datetime | None = None) -> dict:
    """Parse one email, extract its events and store them. Safe to call twice on the same email."""
    now = now or db.utcnow()
    parsed = parse_email(raw)
    if conn.execute("SELECT 1 FROM email_messages WHERE message_id = ?", (parsed.message_id,)).fetchone():
        return {"status": "duplicate", "subject": parsed.subject, "events": []}

    user_id = user_id or user_for_recipients(conn, parsed.recipients)
    extractor = extractor or default_extractor()
    events, error = [], None
    try:
        events = to_events(parsed, extractor.extract(parsed), now)
    except ExtractionError as exc:
        error = str(exc)
    except Exception as exc:  # API/network errors: record and keep the inbox moving
        log.exception("extraction failed for %s", parsed.message_id)
        error = f"{type(exc).__name__}: {exc}"

    status = "error" if error else ("ok" if events else "no_events")
    with conn:
        if events:
            db.upsert_events(conn, events)
            if user_id:
                conn.executemany("INSERT OR IGNORE INTO event_recipients VALUES (?, ?)",
                                 [(e["id"], user_id) for e in events])
        conn.execute(
            "INSERT INTO email_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parsed.message_id, user_id, db.iso(now), db.iso(parsed.sent_at), parsed.from_addr,
             parsed.list_name, parsed.subject, extractor.name, status, len(events), error),
        )
    return {"status": status, "subject": parsed.subject, "error": error, "user_id": user_id,
            "events": [{"id": e["id"], "title": e["title"], "start": e["start"]} for e in events]}


# ---------------------------------------------------------------- inbound paths

def import_files(conn: sqlite3.Connection, paths: list[Path], extractor: Extractor | None = None) -> list[dict]:
    results = []
    for path in paths:
        if path.suffix.lower() == ".mbox":
            for msg in mailbox.mbox(str(path)):
                results.append(process(conn, msg.as_bytes(), extractor))
        else:
            results.append(process(conn, path.read_bytes(), extractor))
    return results


def poll_imap(conn: sqlite3.Connection, extractor: Extractor | None = None) -> list[dict]:
    """Process unread mail in a dedicated inbox and mark it read. Configure via CAMPUSREC_IMAP_* env vars."""
    host = os.environ["CAMPUSREC_IMAP_HOST"]
    user = os.environ["CAMPUSREC_IMAP_USER"]
    password = os.environ["CAMPUSREC_IMAP_PASSWORD"]
    folder = os.environ.get("CAMPUSREC_IMAP_FOLDER", "INBOX")
    results = []
    with imaplib.IMAP4_SSL(host) as imap:
        imap.login(user, password)
        imap.select(folder)
        _, data = imap.search(None, "UNSEEN")
        for num in data[0].split():
            _, parts = imap.fetch(num, "(BODY.PEEK[])")
            raw = next(p[1] for p in parts if isinstance(p, tuple))
            results.append(process(conn, raw, extractor))
            imap.store(num, "+FLAGS", "\\Seen")
    return results


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser(prog="python -m campusrec.emails")
    sub = ap.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import", help="process .eml files or .mbox exports")
    imp.add_argument("paths", nargs="+", type=Path)
    imp_poll = sub.add_parser("imap", help="poll an IMAP inbox")
    imp_poll.add_argument("--every", type=int, default=0, help="repeat every N minutes (default: once)")
    args = ap.parse_args(argv)

    conn = db.connect()
    if args.cmd == "import":
        results = import_files(conn, args.paths)
    else:
        while True:
            results = poll_imap(conn)
            if not args.every:
                break
            for r in results:
                print(r)
            time.sleep(args.every * 60)
    for r in results:
        print(f"[{r['status']}] {r['subject']!r}: {len(r['events'])} event(s)" + (f" — {r['error']}" if r.get("error") else ""))


if __name__ == "__main__":
    main(sys.argv[1:])
