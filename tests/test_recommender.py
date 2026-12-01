from datetime import datetime, timedelta, timezone

import pytest

from campusrec import db, recommender

NOW = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)


def ev(i, title, hours, organizer="Club", description="", categories=(), duration=1, private=0):
    start = NOW + timedelta(hours=hours)
    return {
        "id": f"t:{i}", "source": "localist", "title": title, "description": description,
        "start": db.iso(start), "end": db.iso(start + timedelta(hours=duration)), "all_day": 0,
        "location": None, "organizer": organizer, "categories": list(categories), "url": None,
        "image_url": None, "is_free": None, "is_private": private, "popularity": 0,
        "dedupe_key": title,
    }


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    db.upsert_events(c, [
        ev(1, "Intro to Machine Learning workshop", 5, "CS Club", "neural networks and AI"),
        ev(2, "Startup pitch night", 30, "eLab", "founders pitch their venture"),
        ev(3, "Jazz ensemble concert", 50, "Music Dept", "live jazz music"),
        ev(4, "Pizza social", 6, "Ski Club", "free pizza and snacks"),
        ev(5, "Deep learning reading group", 70, "CS Club", "AI papers"),
        ev(6, "Members-only meeting", 8, "Secret Society", private=1),
    ])
    c.execute("INSERT INTO users (id, name, interests) VALUES (1, 'A', 'AI, free food')")
    c.commit()
    return c


def ids(recs):
    return [r["id"] for r in recs]


def test_interests_rank_matching_events_first(conn):
    recs = recommender.recommend(conn, 1, days=7, now=NOW)
    top = ids(recs)[:3]
    assert "t:1" in top and "t:4" in top
    assert "t:6" not in ids(recs)  # private hidden by default
    assert ids(recs).index("t:3") > ids(recs).index("t:1")


def test_dismiss_and_going_leave_feed_and_going_shows_in_plans(conn):
    conn.execute("INSERT INTO feedback VALUES (1, 't:4', 'dismissed', '')")
    conn.execute("INSERT INTO feedback VALUES (1, 't:2', 'going', '')")
    conn.commit()
    recs = ids(recommender.recommend(conn, 1, days=7, now=NOW))
    assert "t:4" not in recs and "t:2" not in recs
    assert ids(recommender.plans(conn, 1, now=NOW)) == ["t:2"]


def test_liked_organizer_gets_boost(conn):
    conn.execute("UPDATE users SET interests = '' WHERE id = 1")
    conn.execute("INSERT INTO feedback VALUES (1, 't:1', 'attended', '')")
    conn.commit()
    recs = recommender.recommend(conn, 1, days=7, now=NOW)
    assert recs[0]["id"] == "t:5"
    assert any("CS Club" in r for r in recs[0]["reasons"])


def test_calendar_conflict_flags_and_penalises(conn):
    e1 = ev(1, "", 5)
    conn.execute("INSERT INTO busy (user_id, start, end, summary) VALUES (1, ?, ?, 'CS 3110 Lecture')",
                 (e1["start"], e1["end"]))
    conn.commit()
    recs = {r["id"]: r for r in recommender.recommend(conn, 1, days=7, now=NOW)}
    assert recs["t:1"]["conflicts"][0]["summary"] == "CS 3110 Lecture"
    assert recs["t:4"]["conflicts"] == []


def test_cold_start_without_interests(conn):
    conn.execute("UPDATE users SET interests = '' WHERE id = 1")
    conn.commit()
    recs = recommender.recommend(conn, 1, days=7, now=NOW)
    assert len(recs) == 5 and recs[0]["reasons"] == ["Popular soon"]


def test_interest_synonyms_use_whole_words():
    assert "painting" not in recommender.expand_interests("startups")
    assert "gallery" in recommender.expand_interests("art")


def test_time_windows_are_in_campus_time():
    utc = timezone.utc
    since, until = recommender.time_window("today", NOW)  # Mon 7am EST
    assert since == NOW and until == datetime(2026, 11, 3, 5, tzinfo=utc)
    assert recommender.time_window("tomorrow", NOW) == (datetime(2026, 11, 3, 5, tzinfo=utc),
                                                        datetime(2026, 11, 4, 5, tzinfo=utc))
    # Friday 5pm to Sunday midnight; the clocks go back on Nov 1, 2026, inside this weekend.
    oct_28 = datetime(2026, 10, 28, 16, tzinfo=utc)
    assert recommender.time_window("weekend", oct_28) == (datetime(2026, 10, 30, 21, tzinfo=utc),
                                                          datetime(2026, 11, 2, 5, tzinfo=utc))
    # Once the weekend has started, it runs from now.
    saturday = datetime(2026, 11, 7, 18, tzinfo=utc)
    assert recommender.time_window("weekend", saturday) == (saturday, datetime(2026, 11, 9, 5, tzinfo=utc))


def test_when_and_free_filters(conn):
    assert set(ids(recommender.recommend(conn, 1, now=NOW, when="today"))) == {"t:1", "t:4"}
    assert ids(recommender.recommend(conn, 1, now=NOW, when="tomorrow")) == ["t:2"]
    assert recommender.recommend(conn, 1, now=NOW, when="weekend") == []
    conn.execute("UPDATE events SET is_free = 1 WHERE id = 't:4'")
    conn.commit()
    assert ids(recommender.recommend(conn, 1, days=7, now=NOW, free_only=True)) == ["t:4"]


def test_saved_lists_starred_events_and_flags_clashes_with_plans(conn):
    conn.execute("INSERT INTO feedback VALUES (1, 't:1', 'interested', '')")
    conn.execute("INSERT INTO feedback VALUES (1, 't:4', 'going', '')")
    conn.execute("UPDATE events SET end = ? WHERE id = 't:1'", (db.iso(NOW + timedelta(hours=7)),))
    conn.commit()
    [s] = recommender.saved(conn, 1, now=NOW)
    assert s["id"] == "t:1" and s["feedback"] == "interested"
    assert [c["summary"] for c in s["conflicts"]] == ["Pizza social"]
    assert "t:1" in ids(recommender.recommend(conn, 1, days=7, now=NOW))  # starred stays in the feed
