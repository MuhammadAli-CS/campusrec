"""Content-based recommender.

Each event becomes a TF-IDF vector over its title, organizer, categories and description.
A student's taste vector = their stated interests + events they liked/attended - events
they dismissed. Events are ranked by similarity, nudged by organizers they follow and by
how soon the event is, and penalised (not hidden) when they clash with the calendar.
"""
from __future__ import annotations

import re
import sqlite3
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

from . import db

FEEDBACK_WEIGHTS = {"interested": 1.0, "going": 1.5, "attended": 2.0}
DISMISS_WEIGHT = 0.6
ORGANIZER_BOOST = 0.06       # per positively-rated event from the same organizer
MAX_ORGANIZER_BOOST = 0.18
SOON_BONUS = 0.04
LIST_BOOST = 0.08            # they're subscribed to the club's listserv
CONFLICT_PENALTY = 0.5       # multiply score when the event clashes with the calendar
MAX_PER_ORGANIZER = 3        # keep the feed from being one club's weekly meetings

# Plain-language interests rarely match event wording; expand the common ones.
INTEREST_SYNONYMS = {
    "free food": "food pizza snacks refreshments lunch dinner breakfast boba bagels catered",
    "ai": "artificial intelligence machine learning ai llm deep learning neural",
    "machine learning": "machine learning ai artificial intelligence data science",
    "startups": "startup entrepreneurship founders venture pitch eship",
    "career": "career recruiting internship networking employer resume info session",
    "outdoors": "outdoor hiking climbing camping kayaking canoeing nature trail",
    "fitness": "fitness workout yoga running gym exercise",
    "music": "music concert band orchestra choir jazz a cappella performance",
    "dance": "dance dancing ballet hip hop salsa",
    "film": "film movie screening cinema",
    "art": "art exhibit gallery painting museum",
    "research": "research seminar lecture colloquium talk symposium",
    "volunteering": "volunteer service community outreach",
    "sustainability": "sustainability climate environment energy",
    "gaming": "gaming games video esports board game",
    "cultural": "cultural culture heritage celebration international",
    "coding": "coding programming software hackathon developer computer science",
    "finance": "finance investing banking trading markets",
    "wellness": "wellness mental health mindfulness meditation wellbeing",
}


def expand_interests(interests: str) -> str:
    text = interests.lower()
    extra = [syn for key, syn in INTEREST_SYNONYMS.items() if re.search(rf"\b{re.escape(key)}\b", text)]
    return " ".join([text, *extra])


def event_doc(e: dict) -> str:
    cats = " ".join(e.get("categories") or [])
    return " ".join([
        e["title"], e["title"],  # title counts double
        e.get("organizer") or "", cats, cats,
        (e.get("description") or "")[:1500],
    ])


def _load_events(conn: sqlite3.Connection, where: str, params: tuple) -> list[dict]:
    return [db.row_to_event(r) for r in conn.execute(f"SELECT * FROM events WHERE {where}", params)]


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


class BusyIndex:
    def __init__(self, blocks: list[dict]):
        self.blocks = sorted(blocks, key=lambda b: b["start"])
        self.starts = [b["start"] for b in self.blocks]

    def overlaps(self, start: str, end: str) -> list[dict]:
        # Blocks starting before `end` that also end after `start`. Calendars are small; scan is fine.
        hi = bisect_left(self.starts, end)
        return [b for b in self.blocks[:hi] if b["end"] > start]

    def conflicts(self, e: dict) -> list[dict]:
        if e["all_day"]:  # exhibits and day-long drop-ins don't need your whole day
            return []
        return [{"summary": b["summary"], "start": b["start"], "end": b["end"]}
                for b in self.overlaps(e["start"], e["end"]) if b.get("event_id") != e["id"]]


def recommend(conn: sqlite3.Connection, user_id: int, days: int = 14, limit: int = 30,
              include_private: bool = False, now: datetime | None = None) -> list[dict]:
    now = now or db.utcnow()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        raise KeyError(user_id)

    feedback = {r["event_id"]: r["kind"] for r in
                conn.execute("SELECT event_id, kind FROM feedback WHERE user_id = ?", (user_id,))}

    window_end = db.iso(now + timedelta(days=days))
    visible, visible_params = db.visible_to(user_id)
    where = "end > ? AND start < ? AND " + visible + ("" if include_private else " AND is_private = 0")
    # Dismissed events are gone; ones they're already going to live in plans(), not the feed.
    candidates = [e for e in _load_events(conn, where, (db.iso(now), window_end, *visible_params))
                  if feedback.get(e["id"]) not in ("dismissed", "going", "attended")]
    # Events from mailing lists they're on, plus the organizers behind those lists.
    from_lists = {r[0] for r in conn.execute("SELECT event_id FROM event_recipients WHERE user_id = ?", (user_id,))}
    list_orgs = {r[0] for r in conn.execute(
        "SELECT DISTINCT e.organizer FROM events e JOIN event_recipients r ON r.event_id = e.id "
        "WHERE r.user_id = ? AND e.organizer IS NOT NULL", (user_id,))}
    if not candidates:
        return []

    history = _load_events(conn, f"id IN ({','.join('?' * len(feedback))})", tuple(feedback)) if feedback else []

    vectorizer = TfidfVectorizer(stop_words="english", sublinear_tf=True, ngram_range=(1, 2),
                                 min_df=1, max_features=60000)
    vectorizer.fit([event_doc(e) for e in candidates + history])
    X = vectorizer.transform([event_doc(e) for e in candidates])

    profile = _build_profile(vectorizer, user["interests"] or "", history, feedback)
    has_profile = profile is not None
    sims = X @ profile if has_profile else np.zeros(X.shape[0])

    liked_orgs = Counter(e["organizer"] for e in history
                         if e.get("organizer") and feedback[e["id"]] in FEEDBACK_WEIGHTS)

    busy = [dict(r) for r in conn.execute("SELECT start, end, summary FROM busy WHERE user_id = ?", (user_id,))]
    # Events they've committed to also count as busy time.
    busy += [{"start": e["start"], "end": e["end"], "summary": e["title"], "event_id": e["id"]}
             for e in history if feedback[e["id"]] == "going"]
    busy_index = BusyIndex(busy)

    features = vectorizer.get_feature_names_out()
    scored = []
    for i, e in enumerate(candidates):
        days_until = max((_parse(e["start"]) - now).total_seconds() / 86400, 0)
        score = float(sims[i])
        score += min(ORGANIZER_BOOST * liked_orgs.get(e.get("organizer"), 0), MAX_ORGANIZER_BOOST)
        score += SOON_BONUS * max(0.0, 1 - days_until / days)
        on_list = e["id"] in from_lists or e.get("organizer") in list_orgs
        if on_list:
            score += LIST_BOOST
        if not has_profile:
            score += 0.02 * e.get("popularity", 0)

        conflicts = busy_index.conflicts(e)
        if conflicts:
            score *= CONFLICT_PENALTY

        reasons = _reasons(e, X[i], profile, features, liked_orgs) if has_profile else ["Popular soon"]
        if on_list:
            reasons = ["From your mailing lists", *reasons][:4]
        scored.append({
            **e,
            "score": round(score, 4),
            "reasons": reasons,
            "conflicts": conflicts,
            "feedback": feedback.get(e["id"]),
        })

    scored.sort(key=lambda s: s["score"], reverse=True)
    return _diversify(scored, limit)


def _build_profile(vectorizer, interests: str, history: list[dict], feedback: dict[str, str]):
    parts = []
    if interests.strip():
        parts.append(_unit(vectorizer.transform([expand_interests(interests)]).toarray()[0]))

    pos = [(e, FEEDBACK_WEIGHTS[feedback[e["id"]]]) for e in history if feedback[e["id"]] in FEEDBACK_WEIGHTS]
    neg = [e for e in history if feedback[e["id"]] == "dismissed"]
    if pos:
        M = vectorizer.transform([event_doc(e) for e, _ in pos]).toarray()
        w = np.array([wt for _, wt in pos])[:, None]
        parts.append(1.2 * _unit((M * w).sum(axis=0)))
    if neg:
        M = vectorizer.transform([event_doc(e) for e in neg]).toarray()
        parts.append(-DISMISS_WEIGHT * _unit(M.sum(axis=0)))

    if not parts or not any(p.any() for p in parts):
        return None
    return _unit(np.sum(parts, axis=0))


def _unit(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v)
    return v / n if n else v


def _reasons(e: dict, x_row, profile: np.ndarray, features, liked_orgs: Counter) -> list[str]:
    reasons = []
    if e.get("organizer") and liked_orgs.get(e["organizer"]):
        reasons.append(f"You liked {e['organizer']} before")
    row = x_row.tocoo()
    contrib = sorted(((row.data[k] * profile[j], features[j]) for k, j in enumerate(row.col)
                      if profile[j] > 0), reverse=True)
    seen = set()
    for _, term in contrib:
        words = set(term.split())
        if words & seen or (len(term) < 4 and term != "ai"):
            continue
        seen |= words
        reasons.append(term)
        if len(reasons) >= 4:
            break
    return reasons


def plans(conn: sqlite3.Connection, user_id: int, now: datetime | None = None) -> list[dict]:
    """Upcoming events the student marked as going, with clashes against calendar and each other."""
    now = now or db.utcnow()
    rows = conn.execute(
        "SELECT e.* FROM events e JOIN feedback f ON f.event_id = e.id "
        "WHERE f.user_id = ? AND f.kind = 'going' AND e.end > ? ORDER BY e.start",
        (user_id, db.iso(now)),
    )
    going = [db.row_to_event(r) for r in rows]
    busy = [dict(r) for r in conn.execute("SELECT start, end, summary FROM busy WHERE user_id = ?", (user_id,))]
    busy += [{"start": e["start"], "end": e["end"], "summary": e["title"], "event_id": e["id"]} for e in going]
    index = BusyIndex(busy)
    for e in going:
        e["feedback"] = "going"
        e["conflicts"] = index.conflicts(e)
    return going


def _diversify(scored: list[dict], limit: int) -> list[dict]:
    """Collapse repeats of the same event, cap per organizer, keep score order."""
    out, overflow = [], []
    per_org: dict[str, int] = defaultdict(int)
    seen_titles: dict[tuple, dict] = {}
    for s in scored:
        key = (s["title"].lower(), s.get("organizer"))
        if key in seen_titles:
            seen_titles[key].setdefault("more_dates", []).append(s["start"])
            continue
        seen_titles[key] = s
        org = s.get("organizer") or s["id"]
        if per_org[org] >= MAX_PER_ORGANIZER:
            overflow.append(s)
            continue
        per_org[org] += 1
        out.append(s)
    return (out + overflow)[:limit]
