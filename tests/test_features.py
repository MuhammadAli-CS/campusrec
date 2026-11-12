from datetime import datetime, timedelta, timezone

import pytest

from campusrec import db, digest, export, recommender, taxonomy

NOW = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)


def test_taxonomy_maps_source_tags_and_text():
    assert taxonomy.classify("Intro to LLMs Workshop", ["Open Event"]) == ["AI & data", "workshop"]
    assert "club meeting" in taxonomy.classify("Sikh Students Association G-Body", ["Open Meeting"])
    assert "food & drink" in taxonomy.classify("Thursday social", [], "Free pizza. Lots of pizza.")
    assert taxonomy.classify("Lecture: Ethics of AI", ["Dialogue/ Discussion"]) == [
        "AI & data", "politics & society", "research & talks"]
    # one passing mention in a description is not enough
    assert "faith" not in taxonomy.classify("Study break", [], "Meet by the chapel entrance")


def test_topics_for_interests():
    assert taxonomy.topics_for_interests("machine learning, hiking, free food") == [
        "AI & data", "food & drink", "outdoors"]


def test_interest_phrases_split_and_expand():
    assert recommender.interest_phrases("ML, AI & robotics / VC") == [
        "machine learning", "artificial intelligence & robotics", "venture capital"]


def test_time_slot_uses_campus_time():
    assert recommender.time_slot("2026-11-07T00:30:00+00:00") == (False, "evening")   # Fri 7:30pm EST
    assert recommender.time_slot("2026-11-07T15:00:00+00:00") == (True, "morning")    # Sat 10am


def test_slot_preferences_need_history_and_favour_their_slot():
    def ev(hours):
        start = NOW + timedelta(hours=hours)
        return {"start": db.iso(start), "all_day": 0}
    assert recommender._slot_preferences([(ev(7), 1.0)]) == {}
    # three weekday-evening outings (NOW is a Monday 7am EST; +12h = 7pm)
    prefs = recommender._slot_preferences([(ev(12), 1.0), (ev(36), 1.0), (ev(60), 1.5)])
    assert prefs[(False, "evening")] > 0.5
    assert prefs[(True, "morning")] < 0


def test_ics_export_round_trips_through_our_parser():
    from campusrec import ics
    e = {"id": "t:1", "title": "Pizza; night, yes", "description": "Line one\nLine two", "location": "Gates G01",
         "start": "2026-11-05T23:30:00+00:00", "end": "2026-11-06T01:00:00+00:00", "all_day": 0,
         "url": "https://x.test/rsvp?id=1", "organizer": "AI Club"}
    text = export.event_to_ics([e])
    [occ] = ics.expand(ics.parse(text), NOW, NOW + timedelta(days=30))
    assert occ.summary == "Pizza; night, yes"
    assert occ.start.isoformat() == "2026-11-05T23:30:00+00:00"
    assert occ.event.text("DESCRIPTION") == "Line one\nLine two\n\nhttps://x.test/rsvp?id=1"
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))


def test_google_calendar_url():
    e = {"title": "Hike", "start": "2026-11-07T15:00:00+00:00", "end": "2026-11-07T18:00:00+00:00",
         "all_day": 0, "location": "Buttermilk Falls", "description": ""}
    url = export.google_calendar_url(e)
    assert "dates=20261107T150000Z%2F20261107T180000Z" in url and "text=Hike" in url


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    start = NOW + timedelta(days=2)
    db.upsert_events(c, [{
        "id": "t:1", "source": "localist", "title": "Machine learning reading group", "description": "",
        "start": db.iso(start), "end": db.iso(start + timedelta(hours=1)), "all_day": 0, "location": "Gates",
        "organizer": "CS Club", "categories": [], "url": None, "image_url": None, "is_free": 1,
        "is_private": 0, "popularity": 0, "dedupe_key": "x"}])
    c.execute("INSERT INTO users (id, name, interests, inbox_token, email, digest_enabled) "
              "VALUES (1, 'Ada Lovelace', 'AI', 'tok', 'ada@example.edu', 1)")
    c.execute("INSERT INTO feedback VALUES (1, 't:1', 'going', '')")
    c.commit()
    return c


def test_digest_builds_html_with_plans_and_subject(conn):
    d = digest.build(conn, 1, now=NOW)
    assert d["subject"].startswith("Your week at Cornell, Ada")
    assert "You&#39;re going to" in d["html"] or "You're going to" in d["html"]
    assert "Machine learning reading group" in d["html"]
    assert "calendar.google.com" in d["html"]


def test_digest_due_only_at_send_time_and_once_a_week(conn, monkeypatch):
    sunday_evening = datetime(2026, 11, 8, 23, 30, tzinfo=timezone.utc)  # Sun 6:30pm EST
    assert digest.due_users(conn, sunday_evening) == [1]
    assert digest.due_users(conn, sunday_evening - timedelta(hours=3)) == []  # too early
    assert digest.due_users(conn, sunday_evening - timedelta(days=1)) == []  # Saturday
    conn.execute("INSERT INTO digests VALUES (1, ?, 3)", (db.iso(sunday_evening - timedelta(days=2)),))
    conn.commit()
    assert digest.due_users(conn, sunday_evening) == []


def test_digest_send_requires_smtp(conn, monkeypatch):
    monkeypatch.setattr("campusrec.config.SMTP_HOST", "")
    with pytest.raises(RuntimeError):
        digest.send(conn, 1, now=NOW)
