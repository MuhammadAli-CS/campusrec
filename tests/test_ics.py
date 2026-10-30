from datetime import datetime, timezone

from campusrec import ics
from campusrec.calendar_sync import busy_blocks

UTC = timezone.utc

# A Google-style export: folded lines, TZID, weekly RRULE crossing the DST change,
# an EXDATE, a moved instance (RECURRENCE-ID), an all-day item and a "free" event.
CAL = "\r\n".join([
    "BEGIN:VCALENDAR",
    "X-WR-TIMEZONE:America/New_York",
    "BEGIN:VEVENT",
    "UID:cs3110",
    "SUMMARY:CS 3110 Lecture\\, Statler",
    "DTSTART;TZID=America/New_York:20261026T101000",
    "DTEND;TZID=America/New_York:20261026T110000",
    "RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20261124T045959Z",
    "EXDATE;TZID=America/New_York:20261109T101000",
    "DESCRIPTION:A long description that is folded",
    "  across two lines",
    "END:VEVENT",
    "BEGIN:VEVENT",
    "UID:cs3110",
    "RECURRENCE-ID;TZID=America/New_York:20261116T101000",
    "SUMMARY:CS 3110 Lecture (moved)",
    "DTSTART;TZID=America/New_York:20261116T140000",
    "DTEND;TZID=America/New_York:20261116T150000",
    "END:VEVENT",
    "BEGIN:VEVENT",
    "UID:bday",
    "SUMMARY:Mom's birthday",
    "DTSTART;VALUE=DATE:20261103",
    "END:VEVENT",
    "BEGIN:VEVENT",
    "UID:focus",
    "SUMMARY:Focus time",
    "TRANSP:TRANSPARENT",
    "DTSTART:20261104T150000Z",
    "DTEND:20261104T160000Z",
    "END:VEVENT",
    "END:VCALENDAR",
])

WINDOW = (datetime(2026, 10, 25, tzinfo=UTC), datetime(2026, 12, 31, tzinfo=UTC))


def test_unfold_and_unescape():
    ev = next(ics.iter_events(ics.parse(CAL)))
    assert ev.text("SUMMARY") == "CS 3110 Lecture, Statler"
    assert ev.text("DESCRIPTION") == "A long description that is folded across two lines"


def test_rrule_exdate_override_and_dst():
    occ = [o for o in ics.expand(ics.parse(CAL), *WINDOW) if o.uid == "cs3110"]
    starts = [o.start.astimezone(UTC).strftime("%m-%d %H:%M") for o in occ]
    # Oct 26 is EDT (UTC-4); Nov 2 onward is EST (UTC-5), wall clock stays 10:10.
    # Nov 9 is excluded, Nov 16 moved to 14:00, Nov 23 is the last one before UNTIL.
    assert starts == ["10-26 14:10", "11-02 15:10", "11-16 19:00", "11-23 15:10"]
    assert occ[2].summary == "CS 3110 Lecture (moved)"


def test_busy_blocks_skip_all_day_and_free(monkeypatch):
    monkeypatch.setattr("campusrec.db.utcnow", lambda: datetime(2026, 10, 25, tzinfo=UTC))
    summaries = {b["summary"] for b in busy_blocks(CAL, days=60)}
    assert "Mom's birthday" not in summaries
    assert "Focus time" not in summaries
    assert "CS 3110 Lecture, Statler" in summaries


def test_campusgroups_categories_param_parsing():
    p = ics.parse_prop("CATEGORIES;X-CG-CATEGORY=event_tags:Fun,Wildlife,Fitness")
    assert p.name == "CATEGORIES"
    assert p.params == {"X-CG-CATEGORY": "event_tags"}
    assert p.value == "Fun,Wildlife,Fitness"


def test_quoted_param_with_colon():
    p = ics.parse_prop('ORGANIZER;CN="Club: Big Red":mailto:a@b.edu')
    assert p.params["CN"] == "Club: Big Red"
    assert p.value == "mailto:a@b.edu"
