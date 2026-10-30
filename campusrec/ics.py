"""Small RFC 5545 (iCalendar) reader.

Handles what we meet in practice: CampusGroups feeds and personal calendar exports
from Google / Outlook / Apple (line folding, TZID, all-day dates, RRULE, EXDATE,
RECURRENCE-ID overrides, cancelled instances).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil import tz as dateutil_tz
from dateutil.rrule import rrulestr

from .config import CAMPUS_TZ


@dataclass
class Prop:
    name: str
    params: dict[str, str]
    value: str


@dataclass
class Component:
    name: str
    props: list[Prop] = field(default_factory=list)
    children: list["Component"] = field(default_factory=list)

    def get(self, name: str) -> Prop | None:
        return next((p for p in self.props if p.name == name), None)

    def get_all(self, name: str) -> list[Prop]:
        return [p for p in self.props if p.name == name]

    def text(self, name: str, default: str = "") -> str:
        p = self.get(name)
        return unescape(p.value).strip() if p else default


@dataclass
class Occurrence:
    uid: str
    summary: str
    start: datetime  # timezone-aware
    end: datetime
    all_day: bool
    event: Component


def unfold(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n[ \t]", "", text)


def unescape(value: str) -> str:
    return re.sub(r"\\([nN\\,;])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def _split_outside_quotes(s: str, sep: str, maxsplit: int = -1) -> list[str]:
    parts, buf, in_quotes = [], [], False
    for ch in s:
        if ch == '"':
            in_quotes = not in_quotes
        if ch == sep and not in_quotes and maxsplit != 0:
            parts.append("".join(buf))
            buf = []
            maxsplit -= 1
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def parse_prop(line: str) -> Prop:
    head, *rest = _split_outside_quotes(line, ":", maxsplit=1)
    value = rest[0] if rest else ""
    parts = _split_outside_quotes(head, ";")
    params = {}
    for p in parts[1:]:
        k, _, v = p.partition("=")
        params[k.upper()] = v.strip('"')
    return Prop(parts[0].upper(), params, value)


def parse(text: str) -> Component:
    root = Component("ROOT")
    stack = [root]
    for line in unfold(text).split("\n"):
        if not line.strip():
            continue
        prop = parse_prop(line)
        if prop.name == "BEGIN":
            comp = Component(prop.value.strip().upper())
            stack[-1].children.append(comp)
            stack.append(comp)
        elif prop.name == "END":
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].props.append(prop)
    return root


def iter_events(comp: Component):
    for child in comp.children:
        if child.name == "VEVENT":
            yield child
        else:
            yield from iter_events(child)


def get_tz(name: str | None):
    for candidate in (name, CAMPUS_TZ):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except Exception:
            pass
        # dateutil also understands Windows zone names that Outlook emits.
        found = dateutil_tz.gettz(candidate)
        if found is not None:
            return found
    return timezone.utc


def parse_dt(prop: Prop, default_tz: str | None = None) -> date | datetime:
    v = prop.value.strip()
    if prop.params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", v):
        return datetime.strptime(v[:8], "%Y%m%d").date()
    is_utc = v.endswith("Z")
    v = v.rstrip("Z")
    fmt = "%Y%m%dT%H%M%S" if len(v) >= 15 else "%Y%m%dT%H%M"
    dt = datetime.strptime(v[:15], fmt)
    if is_utc:
        return dt.replace(tzinfo=timezone.utc)
    return dt.replace(tzinfo=get_tz(prop.params.get("TZID") or default_tz))


def parse_duration(value: str) -> timedelta | None:
    m = re.fullmatch(
        r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value.strip()
    )
    if not m:
        return None
    sign, w, d, h, mi, s = m.groups()
    td = timedelta(weeks=int(w or 0), days=int(d or 0), hours=int(h or 0),
                   minutes=int(mi or 0), seconds=int(s or 0))
    return -td if sign == "-" else td


def _as_datetime(value: date | datetime, tzinfo) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, time(), tzinfo=tzinfo)


def _key(uid: str, dt: datetime) -> tuple[str, str]:
    return uid, dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S")


def expand(root: Component, window_start: datetime, window_end: datetime) -> list[Occurrence]:
    """Return every event occurrence overlapping [window_start, window_end)."""
    cal = next((c for c in root.children if c.name == "VCALENDAR"), root)
    default_tz = cal.text("X-WR-TIMEZONE") or None
    tzinfo_default = get_tz(default_tz)

    overridden: set[tuple[str, str]] = set()
    singles: list[Component] = []
    bases: list[Component] = []
    for ev in iter_events(root):
        rid = ev.get("RECURRENCE-ID")
        if rid is not None:
            overridden.add(_key(ev.text("UID"), _as_datetime(parse_dt(rid, default_tz), tzinfo_default)))
            singles.append(ev)
        else:
            bases.append(ev)

    out: list[Occurrence] = []
    for ev in bases + singles:
        if ev.text("STATUS").upper() == "CANCELLED" or ev.get("DTSTART") is None:
            continue
        uid = ev.text("UID")
        raw_start = parse_dt(ev.get("DTSTART"), default_tz)
        all_day = not isinstance(raw_start, datetime)
        tzinfo = raw_start.tzinfo if isinstance(raw_start, datetime) else tzinfo_default
        start = _as_datetime(raw_start, tzinfo)

        if ev.get("DTEND") is not None:
            end = _as_datetime(parse_dt(ev.get("DTEND"), default_tz), tzinfo)
        elif ev.get("DURATION") is not None:
            end = start + (parse_duration(ev.get("DURATION").value) or timedelta())
        else:
            end = start + (timedelta(days=1) if all_day else timedelta())
        duration = max(end - start, timedelta())

        starts = [start]
        rrule = ev.get("RRULE")
        if rrule is not None and ev.get("RECURRENCE-ID") is None:
            starts = _expand_rrule(ev, rrule.value, start, duration, window_start, window_end, default_tz)
            starts = [s for s in starts if _key(uid, s) not in overridden]

        for s in starts:
            e = s + duration
            if s < window_end and e > window_start:
                out.append(Occurrence(uid, ev.text("SUMMARY"), s, e, all_day, ev))
    out.sort(key=lambda o: o.start)
    return out


def _expand_rrule(ev: Component, rule: str, start: datetime, duration: timedelta,
                  window_start: datetime, window_end: datetime, default_tz: str | None) -> list[datetime]:
    # Expand in naive local wall-clock time so weekly 10am stays 10am across DST.
    tzinfo = start.tzinfo
    local_start = start.replace(tzinfo=None)
    try:
        rset = rrulestr(rule, dtstart=local_start, ignoretz=True, forceset=True)
    except (ValueError, TypeError):
        return [start]
    for ex in ev.get_all("EXDATE"):
        for value in ex.value.split(","):
            exdt = _as_datetime(parse_dt(Prop("EXDATE", ex.params, value), default_tz), tzinfo)
            rset.exdate(exdt.astimezone(tzinfo).replace(tzinfo=None))
    lo = (window_start - duration).astimezone(tzinfo).replace(tzinfo=None)
    hi = window_end.astimezone(tzinfo).replace(tzinfo=None)
    return [d.replace(tzinfo=tzinfo) for d in rset.between(lo, hi, inc=True)]
