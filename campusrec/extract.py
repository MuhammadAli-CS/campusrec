"""Turn an announcement email into structured events.

ClaudeExtractor is the real one. HeuristicExtractor is a regex fallback so the app
still works (roughly) without an API key, and so tests run offline.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from . import config, ics

if TYPE_CHECKING:
    from .emails import ParsedEmail

DEFAULT_MODEL = "claude-opus-5-5"
MAX_EMAIL_CHARS = 150_000  # a few very long newsletters; anything bigger is not an announcement


class ExtractionError(RuntimeError):
    pass


class Extractor(Protocol):
    name: str

    def extract(self, email: "ParsedEmail") -> list[dict]:
        """Return events shaped like EVENT_SCHEMA items (empty strings for unknowns)."""


SYSTEM_PROMPT = """You read emails sent to university students (club listservs, department newsletters, forwarded announcements) and pull out the events in them.

Return every distinct event a student could show up to. Rules:
- Only attendable events with a specific date. Skip application deadlines, job postings, surveys, recruiting forms, and events that already happened before the email was sent.
- A newsletter may list many events: return each separately. A recurring event ("every Tuesday") gets one entry for its next occurrence after the sent date.
- Resolve relative dates ("this Friday", "tomorrow") against the email's sent date. Write times in local campus time as YYYY-MM-DDTHH:MM with no timezone. If no time is given, set all_day to true and use T00:00.
- Leave end empty if no end time is given.
- organizer is the club or department hosting the event, not the mailing-list software or a person forwarding the email.
- description: one to three plain sentences on what a student would want to know. Mention food if it is offered.
- categories: one to five short topic tags, e.g. "career", "AI", "dance", "info session", "social".
- Use an empty string for anything the email does not say. Never invent details."""

EVENT_SCHEMA = {
    "type": "object",
    "properties": {
        "events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "start": {"type": "string", "description": "Local time, YYYY-MM-DDTHH:MM"},
                    "end": {"type": "string", "description": "Local time, YYYY-MM-DDTHH:MM, or empty"},
                    "all_day": {"type": "boolean"},
                    "location": {"type": "string"},
                    "organizer": {"type": "string"},
                    "description": {"type": "string"},
                    "categories": {"type": "array", "items": {"type": "string"}},
                    "free_food": {"type": "boolean"},
                    "is_free": {"type": "boolean", "description": "True if attending costs nothing"},
                    "rsvp_url": {"type": "string"},
                },
                "required": ["title", "start", "end", "all_day", "location", "organizer", "description",
                             "categories", "free_food", "is_free", "rsvp_url"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["events"],
    "additionalProperties": False,
}


def email_prompt(email: "ParsedEmail") -> str:
    sent_local = email.sent_at.astimezone(ics.get_tz(config.CAMPUS_TZ))
    return "\n".join([
        f"Sent: {sent_local:%A, %B %d, %Y %I:%M %p} ({config.CAMPUS_TZ})",
        f"From: {email.from_name} <{email.from_addr}>",
        f"Mailing list: {email.list_name or 'unknown'}",
        f"Subject: {email.subject}",
        "",
        email.body,
    ])


class ClaudeExtractor:
    name = "claude"

    def __init__(self, client=None, model: str | None = None):
        if client is None:
            import anthropic
            client = anthropic.Anthropic()
        self.client = client
        self.model = model or os.environ.get("CAMPUSREC_EXTRACT_MODEL", DEFAULT_MODEL)

    def extract(self, email: "ParsedEmail") -> list[dict]:
        prompt = email_prompt(email)
        if len(prompt) > MAX_EMAIL_CHARS:
            raise ExtractionError(f"Email is too long to process ({len(prompt):,} characters)")
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            # If a safety classifier declines, the API retries on a fallback model inside the same call.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": EVENT_SCHEMA}},
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )
        if response.stop_reason == "refusal":
            raise ExtractionError("The model declined to process this email")
        if response.stop_reason == "max_tokens":
            raise ExtractionError("Extraction output was cut off")
        text = next((b.text for b in response.content if b.type == "text"), None)
        if text is None:
            raise ExtractionError("No extraction output returned")
        return json.loads(text)["events"]


# ---------------------------------------------------------------- heuristic fallback

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", re.I)
_NUMDATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY_RE = re.compile(r"\b(today|tonight|tomorrow|" + "|".join(_WEEKDAYS) + r")\b", re.I)
_AMPM = r"(am|pm|a\.m\.|p\.m\.)"
_RANGE_RE = re.compile(
    rf"\b(\d{{1,2}})(?::(\d{{2}}))?\s*{_AMPM}?\s*(?:-|–|—|to|until)\s*(\d{{1,2}})(?::(\d{{2}}))?\s*{_AMPM}", re.I)
_TIME_RE = re.compile(rf"\b(\d{{1,2}})(?::(\d{{2}}))?\s*{_AMPM}|\b(noon)\b", re.I)
_LOCATION_LINE_RE = re.compile(r"^\s*(?:where|location|place|venue|room)\s*[:\-–]\s*(.+?)\s*$", re.I | re.M)
_LOCATION_INLINE_RE = re.compile(
    r"\b(?:in|at)\s+((?:[A-Z][\w'’.]*\s){0,4}(?:Hall|Center|Centre|Library|Auditorium|Lounge|Theatre|Theater|"
    r"Building|Barn|Commons|Room|Lab|Gym|Field|Quad|Chapel|House)(?:\s+(?:[A-Z]?\d+[A-Z]?|Room\s+\w+))?)")
_FOOD_RE = re.compile(r"\b(free food|pizza|food|snacks|refreshments|lunch|dinner|breakfast|boba|bagels|"
                      r"donuts|cookies|catered|dessert)\b", re.I)


def _hour(h: str, m: str | None, ampm: str | None) -> tuple[int, int]:
    hour, minute = int(h) % 12, int(m or 0)
    if ampm and ampm.lower().startswith("p"):
        hour += 12
    return hour, minute


class HeuristicExtractor:
    name = "heuristic"

    def extract(self, email: "ParsedEmail") -> list[dict]:
        tz = ics.get_tz(config.CAMPUS_TZ)
        sent = email.sent_at.astimezone(tz)
        title, prefix_org = self._title(email.subject)
        text = f"{email.subject}\n{email.body}"

        day = self._date(text, sent)
        if day is None:
            return []

        start_hm = end_hm = None
        if m := _RANGE_RE.search(text):
            sh, sm, sap, eh, em, eap = m.groups()
            end_hm = _hour(eh, em, eap)
            start_hm = _hour(sh, sm, sap or eap)
            if start_hm > end_hm and not sap:  # "11-1pm" means 11am
                start_hm = _hour(sh, sm, "am")
        elif m := _TIME_RE.search(text):
            start_hm = (12, 0) if m.group(5) else _hour(m.group(1), m.group(2), m.group(3))

        start = datetime(day.year, day.month, day.day, *(start_hm or (0, 0)))
        end = datetime(day.year, day.month, day.day, *end_hm) if end_hm else None

        location = ""
        if m := _LOCATION_LINE_RE.search(email.body):
            location = m.group(1)
        elif m := _LOCATION_INLINE_RE.search(text):
            location = m.group(1).strip()

        free_food = bool(_FOOD_RE.search(text))
        summary = re.sub(r"\s+", " ", email.body).strip()
        return [{
            "title": title,
            "start": start.strftime("%Y-%m-%dT%H:%M"),
            "end": end.strftime("%Y-%m-%dT%H:%M") if end else "",
            "all_day": start_hm is None,
            "location": location[:200],
            "organizer": prefix_org or email.list_name or email.from_name or "",
            "description": summary[:400],
            "categories": [],
            "free_food": free_food,
            "is_free": free_food or bool(re.search(r"\bfree\b", text, re.I)),
            "rsvp_url": "",
        }]

    @staticmethod
    def _title(subject: str) -> tuple[str, str]:
        s = subject.strip()
        while (m := re.match(r"^\s*(re|fw|fwd)\s*:\s*", s, re.I)):
            s = s[m.end():]
        org = ""
        if m := re.match(r"^\s*\[([^\]]+)\]\s*", s):
            org, s = m.group(1).strip(), s[m.end():]
        return (s.strip() or subject.strip() or "Untitled event"), org

    @staticmethod
    def _date(text: str, sent: datetime):
        today = sent.date()

        def roll_year(month: int, day: int):
            try:
                d = today.replace(month=month, day=day)
            except ValueError:
                return None
            return d.replace(year=d.year + 1) if d < today - timedelta(days=30) else d

        if m := _MONTH_RE.search(text):
            return roll_year(_MONTHS.index(m.group(1)[:3].lower()) + 1, int(m.group(2)))
        if m := _NUMDATE_RE.search(text):
            month, day = int(m.group(1)), int(m.group(2))
            if 1 <= month <= 12 and 1 <= day <= 31:
                return roll_year(month, day)
        if m := _WEEKDAY_RE.search(text):
            word = m.group(1).lower()
            if word in ("today", "tonight"):
                return today
            if word == "tomorrow":
                return today + timedelta(days=1)
            return today + timedelta(days=(_WEEKDAYS.index(word) - today.weekday()) % 7)
        return None


def default_extractor() -> Extractor:
    choice = os.environ.get("CAMPUSREC_EXTRACTOR", "").lower()
    if choice == "heuristic" or (not choice and not os.environ.get("ANTHROPIC_API_KEY")):
        return HeuristicExtractor()
    return ClaudeExtractor()
