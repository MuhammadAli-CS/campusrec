import json
from datetime import datetime, timedelta, timezone

import pytest

from campusrec import db, evaluate

NOW = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)


def test_metrics():
    assert evaluate.ndcg([2, 0, 1], [2, 1], 10) == pytest.approx(
        (3 + 1 / 2) / (3 + 1 / 1.5849625007211562))
    assert evaluate.ndcg([0, 0], [], 10) == 0.0
    assert evaluate.precision([1, 0, 2, 0], 4) == 0.5
    assert evaluate.mrr([0, 0, 1], 10) == pytest.approx(1 / 3)
    assert evaluate.mrr([0, 0], 10) == 0.0
    lo, hi = evaluate.bootstrap_diff([1.0, 1.0, 1.0], [0.0, 0.0, 0.0])
    assert lo == hi == 1.0


def ev(i, title, hours, description="", organizer="Club"):
    start = NOW + timedelta(hours=hours)
    return {"id": f"t:{i}", "source": "localist", "title": title, "description": description,
            "start": db.iso(start), "end": db.iso(start + timedelta(hours=1)), "all_day": 0, "location": None,
            "organizer": organizer, "categories": [], "url": None, "image_url": None, "is_free": None,
            "is_private": 0, "popularity": 0, "dedupe_key": title}


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    db.upsert_events(c, [
        ev(1, "Pottery night", 2, "clay and wheels", "Art Club"),
        ev(2, "Bake sale", 3, "cookies", "Bakers"),
        ev(3, "Machine learning reading group", 30, "neural network papers", "CS Club"),
        ev(4, "Deep learning seminar", 50, "machine learning research talk", "CS Dept"),
    ])
    c.commit()
    return c


def test_label_pools_variants_and_records_ratings(conn, tmp_path):
    answers = iter(["2", "1", "s", "0", "q"])
    n = evaluate.label(conn, "ml", "machine learning", days=7, depth=10, eval_dir=tmp_path,
                       ask=lambda _: next(answers), out=lambda *_: None, as_of=NOW)
    assert n == 3
    profiles = json.loads((tmp_path / "profiles.json").read_text())
    assert profiles["ml"]["interests"] == "machine learning"
    assert len(evaluate.load_judgments(tmp_path)["ml"]) == 3
    # the real database is untouched: no leftover eval users
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def test_recommender_eval_hybrid_beats_chronological(conn, tmp_path):
    evaluate.save_profiles({"ml": {"interests": "machine learning", "as_of": db.iso(NOW), "days": 7}}, tmp_path)
    judgments = [("Machine learning reading group", "CS Club", 2), ("Deep learning seminar", "CS Dept", 2),
                 ("Pottery night", "Art Club", 0), ("Bake sale", "Bakers", 0)]
    with (tmp_path / "judgments.jsonl").open("w") as f:
        for title, org, lab in judgments:
            f.write(json.dumps({"profile": "ml", "key": f"{title.lower()}|{org.lower()}", "label": lab}) + "\n")
    r = evaluate.evaluate_recommender(conn, k=2, eval_dir=tmp_path, variants=["chronological", "tfidf", "hybrid"])
    assert r["profiles"] == ["ml"]
    assert r["variants"]["hybrid"]["ndcg"] == pytest.approx(1.0)
    assert r["variants"]["tfidf"]["ndcg"] == pytest.approx(1.0)
    assert r["variants"]["chronological"]["ndcg"] == 0.0  # soonest-first shows pottery and the bake sale
    assert "| hybrid |" in evaluate.format_recommender(r)


def test_variant_restores_weights():
    before = evaluate.recommender.TFIDF_WEIGHT
    with evaluate.variant("embeddings"):
        assert evaluate.recommender.TFIDF_WEIGHT == 0
    assert evaluate.recommender.TFIDF_WEIGHT == before


def test_event_matching_and_field_scores():
    gold = [{"title": "Intro to LLMs Workshop", "start": "2026-11-05T18:30", "end": "2026-11-05T20:00",
             "location": "Gates Hall G01"},
            {"title": "Paper reading", "start": "2026-11-10T17:00", "end": "", "location": ""}]
    pred = [{"title": "Intro to LLMs", "start": "2026-11-05T18:30", "end": "2026-11-05T19:30", "location": "Gates G01"},
            {"title": "Something else entirely", "start": "2026-11-12T17:00", "end": "", "location": ""}]
    assert len(evaluate.match_events(gold, pred)) == 1
    s = evaluate.score_extraction([(gold, pred)])
    assert s["precision"] == 0.5 and s["recall"] == 0.5
    assert s["title"] == 0.5 and s["start"] == 0.5     # 1 of 2 gold events right; the missed one counts as wrong
    assert s["end"] == 0.0                              # only gold events with an end are scored
    assert s["location"] == 0.5


EML = b"""\
Message-ID: <x1@list.cornell.edu>
Date: Mon, 2 Nov 2026 09:12:00 -0500
From: Cornell AI Club <aiclub@cornell.edu>
Subject: [AI Club] Intro to LLMs Workshop

Join us Thursday, November 5 from 6:30-8pm. Where: Gates Hall G01. Free pizza!
"""


def test_extraction_eval_end_to_end(tmp_path):
    (tmp_path / "emails").mkdir()
    (tmp_path / "emails" / "a.eml").write_bytes(EML)
    assert evaluate.init_email_labels(tmp_path) == 1
    labels = json.loads((tmp_path / "emails" / "labels.json").read_text())
    assert labels["a.eml"]["labeled"] is False and labels["a.eml"]["subject"].startswith("[AI Club]")
    labels["a.eml"].update(labeled=True, events=[{"title": "Intro to LLMs Workshop", "start": "2026-11-05T18:30",
                                                  "end": "2026-11-05T20:00", "location": "Gates Hall G01"}])
    (tmp_path / "emails" / "labels.json").write_text(json.dumps(labels))
    r = evaluate.evaluate_extraction(["heuristic"], tmp_path)["heuristic"]
    assert r["emails"] == 1 and r["recall"] == 1.0 and r["start"] == 1.0 and r["end"] == 1.0
    assert "| heuristic |" in evaluate.format_extraction({"heuristic": r})
