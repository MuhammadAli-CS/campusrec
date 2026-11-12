"""Get an event out of CampusRec and into the student's own calendar."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlencode

from . import db


def _ics_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    # RFC 5545: lines over 75 octets are folded with CRLF + space.
    out, enc = [], line.encode("utf-8")
    while len(enc) > 75:
        cut = 75
        while cut > 0 and (enc[cut] & 0xC0) == 0x80:  # don't split a UTF-8 sequence
            cut -= 1
        out.append(enc[:cut].decode("utf-8"))
        enc = b" " + enc[cut:]
    out.append(enc.decode("utf-8"))
    return "\r\n".join(out)


def _stamp(iso: str, all_day: bool) -> str:
    dt = datetime.fromisoformat(iso).astimezone(timezone.utc)
    return dt.strftime("%Y%m%d") if all_day else dt.strftime("%Y%m%dT%H%M%SZ")


def event_to_ics(events: list[dict], calendar_name: str = "CampusRec") -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//CampusRec//EN", "CALSCALE:GREGORIAN",
             f"X-WR-CALNAME:{_ics_escape(calendar_name)}"]
    now = db.utcnow().strftime("%Y%m%dT%H%M%SZ")
    for e in events:
        all_day = bool(e.get("all_day"))
        value = ";VALUE=DATE" if all_day else ""
        desc = (e.get("description") or "")[:2000]
        if e.get("url"):
            desc = f"{desc}\n\n{e['url']}".strip()
        lines += [
            "BEGIN:VEVENT",
            f"UID:{e['id']}@campusrec",
            f"DTSTAMP:{now}",
            f"DTSTART{value}:{_stamp(e['start'], all_day)}",
            f"DTEND{value}:{_stamp(e['end'], all_day)}",
            f"SUMMARY:{_ics_escape(e['title'])}",
        ]
        if e.get("location"):
            lines.append(f"LOCATION:{_ics_escape(e['location'])}")
        if desc:
            lines.append(f"DESCRIPTION:{_ics_escape(desc)}")
        if e.get("url"):
            lines.append(f"URL:{e['url']}")
        if e.get("organizer"):
            lines.append(f"ORGANIZER;CN={_ics_escape(e['organizer'])}:mailto:noreply@campusrec.invalid")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(ln) for ln in lines) + "\r\n"


def google_calendar_url(e: dict) -> str:
    all_day = bool(e.get("all_day"))
    details = (e.get("description") or "")[:1500]
    if e.get("url"):
        details = f"{details}\n\n{e['url']}".strip()
    params = {
        "action": "TEMPLATE",
        "text": e["title"],
        "dates": f"{_stamp(e['start'], all_day)}/{_stamp(e['end'], all_day)}",
        "details": details,
        "location": e.get("location") or "",
    }
    return "https://calendar.google.com/calendar/render?" + urlencode(params)
