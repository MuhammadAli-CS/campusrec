"""Content-based recommender.

Each event is scored for a student from several signals, added up:
  * meaning: cosine similarity between a sentence embedding of the event and the student's
    taste vector (interests + liked events - dismissed events). Falls back to TF-IDF alone
    when the embedding model isn't installed.
  * words: TF-IDF similarity on the same texts (good at exact names: "Hillel", "CS 3110").
  * topics: overlap between the event's canonical topics and the student's.
  * habits: organizers they've liked, listservs they're on, and the times of day /
    days of the week they actually go out.
  * timing: a small bonus for sooner events; a penalty (not a hide) for calendar clashes.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from bisect import bisect_left
from collections import Counter, OrderedDict, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
from scipy.sparse import vstack as sp_vstack
from sklearn.feature_extraction.text import TfidfVectorizer

from . import config, db, embeddings
from .taxonomy import topics_for_interests

FEEDBACK_WEIGHTS = {"interested": 1.0, "going": 1.5, "attended": 2.0}
DISMISS_WEIGHT = 0.6
TFIDF_WEIGHT = 0.8
SEMANTIC_WEIGHT = 0.8        # embedding cosine above SEMANTIC_FLOOR, scaled
SEMANTIC_FLOOR = 0.2         # MiniLM cosine for unrelated campus events: median 0.11, 90th pct 0.20
SEMANTIC_REASON_MIN = 0.1    # cosine of floor+0.1 before we claim "close to your interest"
TOPIC_BOOST = 0.06           # all of the event's topics are ones the student cares about
ORGANIZER_BOOST = 0.06       # per positively-rated event from the same organizer
MAX_ORGANIZER_BOOST = 0.18
SOON_BONUS = 0.04
LIST_BOOST = 0.08            # they're subscribed to the club's listserv
TIME_BOOST = 0.04            # the slot (weekday evening, weekend afternoon, ...) they usually pick
MIN_TIME_HISTORY = 3         # don't guess habits from fewer events than this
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

# The embedding model doesn't know campus shorthand.
ABBREVIATIONS = {
    "ml": "machine learning", "ai": "artificial intelligence", "cs": "computer science",
    "ece": "electrical engineering", "ee": "electrical engineering", "meche": "mechanical engineering",
    "bio": "biology", "chem": "chemistry", "econ": "economics", "psych": "psychology",
    "premed": "pre-med medicine", "prelaw": "pre-law", "vc": "venture capital", "ib": "investment banking",
    "hci": "human-computer interaction", "ux": "user experience design", "crypto": "cryptocurrency",
    "esports": "competitive video gaming", "dnd": "dungeons and dragons", "d&d": "dungeons and dragons",
    "acapella": "a cappella singing", "ultimate": "ultimate frisbee", "bjj": "jiu-jitsu martial arts",
}

SLOT_NAMES = {
    (False, "morning"): "weekday mornings", (False, "afternoon"): "weekday afternoons",
    (False, "evening"): "weekday evenings", (True, "morning"): "weekend mornings",
    (True, "afternoon"): "weekend afternoons", (True, "evening"): "weekend evenings",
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
        " ".join(e.get("topics") or []),
        (e.get("description") or "")[:1500],
    ])


def _load_events(conn: sqlite3.Connection, where: str, params: tuple) -> list[dict]:
    return [db.row_to_event(r) for r in conn.execute(f"SELECT * FROM events WHERE {where}", params)]


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def time_slot(start_iso: str) -> tuple[bool, str]:
    """(is_weekend, morning|afternoon|evening) in campus time."""
    local = _parse(start_iso).astimezone(ZoneInfo(config.CAMPUS_TZ))
    part = "morning" if local.hour < 12 else "afternoon" if local.hour < 17 else "evening"
    return local.weekday() >= 5, part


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


def time_window(when: str, now: datetime) -> tuple[datetime, datetime]:
    """(since, until), in `now`'s timezone, for "today", "tomorrow" or "weekend", in campus time.
    The weekend runs Friday 5pm to Sunday midnight; once it has started, it runs from now."""
    tz = ZoneInfo(config.CAMPUS_TZ)
    local = now.astimezone(tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if when == "today":
        since, until = local, midnight + timedelta(days=1)
    elif when == "tomorrow":
        since, until = midnight + timedelta(days=1), midnight + timedelta(days=2)
    elif when == "weekend":
        friday = midnight + timedelta(days=4 - local.weekday())  # this week's (past if it's Sat/Sun)
        since, until = max(local, friday.replace(hour=17)), friday + timedelta(days=3)
    else:
        raise ValueError(when)
    # zoneinfo datetimes add in wall-clock time, so a DST change inside the window is handled.
    return since.astimezone(now.tzinfo), until.astimezone(now.tzinfo)


def recommend(conn: sqlite3.Connection, user_id: int, days: int = 14, limit: int = 30,
              include_private: bool = False, topics: list[str] | None = None,
              now: datetime | None = None, when: str | None = None,
              free_only: bool = False) -> list[dict]:
    """Ranked upcoming events. `when` ("today", "tomorrow", "weekend") narrows the window instead
    of `days`; `free_only` keeps events marked free to attend."""
    now = now or db.utcnow()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        raise KeyError(user_id)
    interests = user["interests"] or ""

    feedback = {r["event_id"]: r["kind"] for r in
                conn.execute("SELECT event_id, kind FROM feedback WHERE user_id = ?", (user_id,))}

    since, until = time_window(when, now) if when else (now, now + timedelta(days=days))
    visible, visible_params = db.visible_to(user_id)
    where = "end > ? AND start < ? AND " + visible + ("" if include_private else " AND is_private = 0")
    if free_only:
        where += " AND is_free = 1"
    # Dismissed events are gone; ones they're already going to live in plans(), not the feed.
    candidates = [e for e in _load_events(conn, where, (db.iso(since), db.iso(until), *visible_params))
                  if feedback.get(e["id"]) not in ("dismissed", "going", "attended")]
    if topics:
        wanted = set(topics)
        candidates = [e for e in candidates if wanted & set(e["topics"])]
    if not candidates:
        return []

    # Events from mailing lists they're on, plus the organizers behind those lists.
    from_lists = {r[0] for r in conn.execute("SELECT event_id FROM event_recipients WHERE user_id = ?", (user_id,))}
    list_orgs = {r[0] for r in conn.execute(
        "SELECT DISTINCT e.organizer FROM events e JOIN event_recipients r ON r.event_id = e.id "
        "WHERE r.user_id = ? AND e.organizer IS NOT NULL", (user_id,))}

    history = _load_events(conn, f"id IN ({','.join('?' * len(feedback))})", tuple(feedback)) if feedback else []
    pos = [(e, FEEDBACK_WEIGHTS[feedback[e["id"]]]) for e in history if feedback[e["id"]] in FEEDBACK_WEIGHTS]
    neg = [e for e in history if feedback[e["id"]] == "dismissed"]

    # --- words
    index = tfidf_index(conn, since)
    vectorizer = index.vectorizer
    X = index.rows(candidates)
    profile = _build_profile(vectorizer, interests, pos, neg)
    has_profile = profile is not None
    word_sims = X @ profile if has_profile else np.zeros(X.shape[0])

    # --- meaning
    sem_sims = np.zeros(len(candidates))
    sem_labels: list[str | None] = [None] * len(candidates)
    sem_profile = _semantic_profile(conn, interests, pos, neg)
    if sem_profile is not None:
        V = embeddings.vectors_for(conn, candidates)
        if V is not None:
            likes, like_labels, dislike = sem_profile
            # Best-matching interest wins: an event only needs to fit one thing they care about.
            all_sims = V @ likes.T
            best_idx = all_sims.argmax(axis=1)
            best = all_sims[np.arange(len(candidates)), best_idx]
            if dislike is not None:
                best = best - DISMISS_WEIGHT * np.maximum(V @ dislike - SEMANTIC_FLOOR, 0.0)
            sem_sims = np.maximum(best - SEMANTIC_FLOOR, 0.0)
            sem_labels = [like_labels[j] if sem_sims[i] >= SEMANTIC_REASON_MIN else None
                          for i, j in enumerate(best_idx)]

    # --- habits
    user_topics = set(topics_for_interests(interests))
    topic_counts = Counter(t for e, _ in pos for t in e["topics"])
    user_topics |= {t for t, n in topic_counts.items() if n >= 2 or len(pos) < 3}
    liked_orgs = Counter(e["organizer"] for e, _ in pos if e.get("organizer"))
    slot_prefs = _slot_preferences(pos)

    busy = [dict(r) for r in conn.execute("SELECT start, end, summary FROM busy WHERE user_id = ?", (user_id,))]
    # Events they've committed to also count as busy time.
    busy += [{"start": e["start"], "end": e["end"], "summary": e["title"], "event_id": e["id"]}
             for e in history if feedback[e["id"]] == "going"]
    busy_index = BusyIndex(busy)

    scored = []
    for i, e in enumerate(candidates):
        days_until = max((_parse(e["start"]) - now).total_seconds() / 86400, 0)
        score = TFIDF_WEIGHT * float(word_sims[i]) + SEMANTIC_WEIGHT * float(sem_sims[i])

        matched_topics = [t for t in e["topics"] if t in user_topics]
        if e["topics"]:
            score += TOPIC_BOOST * len(matched_topics) / len(e["topics"])
        score += min(ORGANIZER_BOOST * liked_orgs.get(e.get("organizer"), 0), MAX_ORGANIZER_BOOST)
        score += SOON_BONUS * max(0.0, 1 - days_until / days)
        on_list = e["id"] in from_lists or e.get("organizer") in list_orgs
        if on_list:
            score += LIST_BOOST
        slot = time_slot(e["start"]) if not e["all_day"] else None
        slot_fit = slot_prefs.get(slot, 0.0) if slot else 0.0
        score += TIME_BOOST * slot_fit
        if not has_profile:
            score += 0.02 * e.get("popularity", 0)

        conflicts = busy_index.conflicts(e)
        if conflicts:
            score *= CONFLICT_PENALTY

        scored.append({
            **e,
            "score": round(score, 4),
            "conflicts": conflicts,
            "feedback": feedback.get(e["id"]),
            "_why": (i, matched_topics, slot, slot_fit, on_list),
        })

    scored.sort(key=lambda s: s["score"], reverse=True)
    out = _diversify(scored, limit)
    # Explanations are the slow part per event, so only build them for what we return.
    for s in out:
        i, matched_topics, slot, slot_fit, on_list = s.pop("_why")
        reasons = (_reasons(s, X[i], profile, index.features, liked_orgs, matched_topics)
                   if has_profile else ["Popular soon"])
        if sem_labels[i]:
            reasons = [sem_labels[i], *[r for r in reasons if r != sem_labels[i]]]
        if slot and slot_fit > 0.5:
            reasons.append(f"You usually go out on {SLOT_NAMES[slot]}")
        if on_list:
            reasons = ["From your mailing lists", *reasons]
        s["reasons"] = reasons[:4]
    return out


class TfidfIndex:
    """TF-IDF fitted once over every event still upcoming, with each event's row precomputed."""

    def __init__(self, events: list[dict]):
        self.vectorizer = TfidfVectorizer(stop_words="english", sublinear_tf=True, ngram_range=(1, 2),
                                          min_df=1, max_features=60000)
        self.matrix = self.vectorizer.fit_transform([event_doc(e) for e in events] or [""])
        self.row = {e["id"]: i for i, e in enumerate(events)}
        self.features = self.vectorizer.get_feature_names_out()

    def rows(self, events: list[dict]):
        """Rows in the order given; events outside the index (e.g. past ones) are transformed on the fly."""
        missing = [e for e in events if e["id"] not in self.row]
        if not missing:
            return self.matrix[[self.row[e["id"]] for e in events]]
        extra = self.vectorizer.transform([event_doc(e) for e in missing])
        extra_row = {e["id"]: i for i, e in enumerate(missing)}
        return sp_vstack([self.matrix[self.row[e["id"]]] if e["id"] in self.row else extra[extra_row[e["id"]]]
                          for e in events]).tocsr()


_INDEX_CACHE: OrderedDict[str, TfidfIndex] = OrderedDict()
_INDEX_CACHE_SIZE = 4
_index_lock = threading.Lock()


def tfidf_index(conn: sqlite3.Connection, since: datetime) -> TfidfIndex:
    """Fitting TF-IDF was most of a request's cost. The corpus is every event ending after the start
    of the day before `since`, and the cache key is a hash of exactly the text that goes into it, so an
    ingest (or a different database, e.g. an eval copy) gets a fresh index and nothing goes stale."""
    cutoff = db.iso(datetime.combine((since - timedelta(days=1)).date(), datetime.min.time(), since.tzinfo))
    h = hashlib.sha1(cutoff.encode())
    for row in conn.execute("SELECT id, title, organizer, categories, topics, substr(description, 1, 1500) "
                            "FROM events WHERE end > ? ORDER BY id", (cutoff,)):
        h.update("\x1f".join(str(v) for v in row).encode("utf-8", "replace"))
        h.update(b"\x1e")
    key = h.hexdigest()
    with _index_lock:
        if key in _INDEX_CACHE:
            _INDEX_CACHE.move_to_end(key)
            return _INDEX_CACHE[key]
    index = TfidfIndex(_load_events(conn, "end > ? ORDER BY id", (cutoff,)))
    with _index_lock:
        _INDEX_CACHE[key] = index
        while len(_INDEX_CACHE) > _INDEX_CACHE_SIZE:
            _INDEX_CACHE.popitem(last=False)
    return index


def _build_profile(vectorizer, interests: str, pos: list[tuple[dict, float]], neg: list[dict]):
    parts = []
    if interests.strip():
        parts.append(_unit(vectorizer.transform([expand_interests(interests)]).toarray()[0]))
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


def interest_phrases(interests: str) -> list[str]:
    """'ML, free food' -> ['machine learning', 'free food']: one phrase per interest, abbreviations spelled out."""
    out = []
    for raw in re.split(r"[,;/\n]+|\band\b", interests.lower()):
        words = [ABBREVIATIONS.get(w, w) for w in raw.strip().split()]
        phrase = " ".join(words).strip()
        if phrase and phrase not in out:
            out.append(phrase)
    return out


def _semantic_profile(conn, interests: str, pos: list[tuple[dict, float]], neg: list[dict]):
    """(likes, labels, dislike): one unit vector per interest plus one for liked events, each with the
    reason shown when it is the best match; dislike may be None."""
    if not embeddings.available():
        return None
    likes, labels = [], []
    phrases = interest_phrases(interests)
    if phrases:
        likes.extend(embeddings.embed_texts(phrases))
        labels.extend(f"Close to your interest: {p}" for p in phrases)
    if pos:
        V = embeddings.vectors_for(conn, [e for e, _ in pos])
        w = np.array([wt for _, wt in pos], dtype=np.float32)[:, None]
        likes.append(_unit((V * w).sum(axis=0)))
        labels.append("Similar to events you liked")
    if not likes:
        return None
    dislike = _unit(embeddings.vectors_for(conn, neg).sum(axis=0)) if neg else None
    return np.stack(likes), labels, dislike


def _slot_preferences(pos: list[tuple[dict, float]]) -> dict[tuple[bool, str], float]:
    """-1..1 per time slot: how much more (or less) often than chance they pick it."""
    timed = [(time_slot(e["start"]), w) for e, w in pos if not e["all_day"]]
    if len(timed) < MIN_TIME_HISTORY:
        return {}
    total = sum(w for _, w in timed)
    counts = Counter()
    for slot, w in timed:
        counts[slot] += w
    n_slots = len(SLOT_NAMES)
    prefs = {}
    for slot in SLOT_NAMES:
        p = (counts[slot] + 0.5) / (total + 0.5 * n_slots)  # smoothed share of their outings in this slot
        prefs[slot] = max(-1.0, min(1.0, p * n_slots - 1))  # lift over an even spread, clipped
    return prefs


def _unit(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v)
    return v / n if n else v


def _reasons(e: dict, x_row, profile: np.ndarray, features, liked_orgs: Counter,
             matched_topics: list[str]) -> list[str]:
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
        if len(reasons) >= 3:
            break
    for t in matched_topics:
        if not any(w in seen for w in t.lower().replace("&", "").split()):
            reasons.append(t)
    return reasons


def _marked(conn: sqlite3.Connection, user_id: int, kind: str, now: datetime) -> list[dict]:
    rows = conn.execute(
        "SELECT e.* FROM events e JOIN feedback f ON f.event_id = e.id "
        "WHERE f.user_id = ? AND f.kind = ? AND e.end > ? ORDER BY e.start",
        (user_id, kind, db.iso(now)),
    )
    return [db.row_to_event(r) for r in rows]


def plans(conn: sqlite3.Connection, user_id: int, now: datetime | None = None) -> list[dict]:
    """Upcoming events the student marked as going, with clashes against calendar and each other."""
    now = now or db.utcnow()
    going = _marked(conn, user_id, "going", now)
    busy = [dict(r) for r in conn.execute("SELECT start, end, summary FROM busy WHERE user_id = ?", (user_id,))]
    busy += [{"start": e["start"], "end": e["end"], "summary": e["title"], "event_id": e["id"]} for e in going]
    index = BusyIndex(busy)
    for e in going:
        e["feedback"] = "going"
        e["conflicts"] = index.conflicts(e)
    return going


def saved(conn: sqlite3.Connection, user_id: int, now: datetime | None = None) -> list[dict]:
    """Upcoming events the student starred as interested, flagged against their calendar and plans."""
    now = now or db.utcnow()
    starred = _marked(conn, user_id, "interested", now)
    busy = [dict(r) for r in conn.execute("SELECT start, end, summary FROM busy WHERE user_id = ?", (user_id,))]
    busy += [{"start": e["start"], "end": e["end"], "summary": e["title"], "event_id": e["id"]}
             for e in _marked(conn, user_id, "going", now)]
    index = BusyIndex(busy)
    for e in starred:
        e["feedback"] = "interested"
        e["conflicts"] = index.conflicts(e)
    return starred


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
