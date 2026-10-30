import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from campusrec import db, emails, recommender
from campusrec.extract import ClaudeExtractor, HeuristicExtractor

NOW = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)  # Monday Nov 2, 10am in Ithaca

LISTSERV = b"""\
Message-ID: <abc123@list.cornell.edu>
Date: Mon, 2 Nov 2026 09:12:00 -0500
From: Cornell AI Club <aiclub@cornell.edu>
To: events+tok1@campusrec.app
List-Id: Cornell AI Club <aiclub-l.list.cornell.edu>
Subject: [AI Club] Intro to LLMs Workshop
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="b1"

--b1
Content-Type: text/html; charset=utf-8

<html><head><style>p{color:red}</style></head><body>
<p>Hi everyone!</p>
<p>Join us <b>Thursday, November 5</b> from 6:30-8pm for a hands-on intro to large language models.</p>
<p>Where: Gates Hall G01</p>
<p>Free pizza will be provided. <a href="https://forms.gle/xyz">RSVP here</a></p>
</body></html>
--b1--
"""


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    c.execute("INSERT INTO users (id, name, interests, inbox_token) VALUES (1, 'A', 'AI', 'tok1')")
    c.execute("INSERT INTO users (id, name, interests, inbox_token) VALUES (2, 'B', 'AI', 'tok2')")
    c.commit()
    return c


def test_parse_html_listserv_email():
    p = emails.parse_email(LISTSERV)
    assert p.subject == "[AI Club] Intro to LLMs Workshop"
    assert p.list_name == "Cornell AI Club"
    assert "events+tok1@campusrec.app" in p.recipients
    assert "color:red" not in p.body
    assert "<https://forms.gle/xyz>" in p.body


def test_heuristic_extracts_date_time_place_food():
    [ev] = HeuristicExtractor().extract(emails.parse_email(LISTSERV))
    assert ev["title"] == "Intro to LLMs Workshop"
    assert ev["organizer"] == "AI Club"
    assert ev["start"] == "2026-11-05T18:30" and ev["end"] == "2026-11-05T20:00"
    assert ev["location"] == "Gates Hall G01"
    assert ev["free_food"] is True


def test_heuristic_resolves_weekday_and_ampm_inference():
    msg = emails.message_from_text("Bake sale tomorrow 11-1pm at Willard Straight Hall", now=NOW)
    [ev] = HeuristicExtractor().extract(emails.parse_email(msg))
    assert ev["start"] == "2026-11-03T11:00" and ev["end"] == "2026-11-03T13:00"


def test_pasted_text_without_headers_is_not_parsed_as_headers():
    msg = emails.message_from_text("Where: Duffield atrium\nWhen: Friday 5pm", now=NOW)
    p = emails.parse_email(msg)
    assert "Where: Duffield atrium" in p.body


def test_process_routes_to_forwarding_user_and_hides_from_others(conn):
    r = emails.process(conn, LISTSERV, HeuristicExtractor(), now=NOW)
    assert r["status"] == "ok" and r["user_id"] == 1
    assert emails.process(conn, LISTSERV, HeuristicExtractor(), now=NOW)["status"] == "duplicate"

    eid = r["events"][0]["id"]
    mine = {e["id"]: e for e in recommender.recommend(conn, 1, days=7, now=NOW)}
    assert eid in mine and mine[eid]["reasons"][0] == "From your mailing lists"
    assert eid not in {e["id"] for e in recommender.recommend(conn, 2, days=7, now=NOW)}


def test_unattributed_email_events_are_public(conn):
    raw = LISTSERV.replace(b"events+tok1@campusrec.app", b"events@campusrec.app")
    r = emails.process(conn, raw, HeuristicExtractor(), now=NOW)
    assert r["user_id"] is None
    assert r["events"][0]["id"] in {e["id"] for e in recommender.recommend(conn, 2, days=7, now=NOW)}


def test_email_with_no_date_records_no_events(conn):
    msg = emails.message_from_text("Reminder: club dues are due. Venmo @aiclub.", now=NOW)
    r = emails.process(conn, msg, HeuristicExtractor(), user_id=1, now=NOW)
    assert r["status"] == "no_events"


class FakeMessages:
    def __init__(self, payload, stop_reason="end_turn"):
        self.payload, self.stop_reason, self.calls = payload, stop_reason, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(stop_reason=self.stop_reason,
                               content=[SimpleNamespace(type="text", text=json.dumps(self.payload))])


def fake_client(payload, **kw):
    msgs = FakeMessages(payload, **kw)
    return SimpleNamespace(beta=SimpleNamespace(messages=msgs)), msgs


def test_claude_extractor_request_and_multi_event_newsletter(conn):
    item = dict(title="", start="", end="", all_day=False, location="", organizer="Cornell AI Club",
                description="", categories=["AI"], free_food=False, is_free=True, rsvp_url="")
    payload = {"events": [
        {**item, "title": "LLM workshop", "start": "2026-11-05T18:30", "end": "2026-11-05T20:00",
         "location": "Gates G01", "free_food": True},
        {**item, "title": "Paper reading", "start": "2026-11-10T17:00"},
        {**item, "title": "Last week's social", "start": "2026-10-20T19:00"},  # already over: dropped
    ]}
    client, msgs = fake_client(payload)
    r = emails.process(conn, LISTSERV, ClaudeExtractor(client=client), now=NOW)

    assert [e["title"] for e in r["events"]] == ["LLM workshop", "Paper reading"]
    req = msgs.calls[0]
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert req["fallbacks"] == "default"
    assert "Thursday" not in req["system"] and "Monday, November 02, 2026" in req["messages"][0]["content"]

    row = db.row_to_event(conn.execute("SELECT * FROM events WHERE title = 'LLM workshop'").fetchone())
    assert row["start"] == "2026-11-05T23:30:00+00:00"  # 6:30pm EST
    assert "free food" in row["categories"] and row["is_free"] is True


def test_claude_refusal_is_recorded_not_raised(conn):
    client, _ = fake_client({"events": []}, stop_reason="refusal")
    r = emails.process(conn, LISTSERV, ClaudeExtractor(client=client), now=NOW)
    assert r["status"] == "error" and "declined" in r["error"]
