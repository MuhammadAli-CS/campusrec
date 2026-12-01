"""Offline evaluation: does ranking find what students want, and does extraction get the details right?

Recommender (graded relevance, pooled judgments):
  python -m campusrec.evaluate label --profile ml-hiker --interests "machine learning, hiking, free food"
  python -m campusrec.evaluate recommender [--k 10]

Email extraction (hand-labelled .eml files in evals/emails/):
  python -m campusrec.evaluate init-email-labels
  python -m campusrec.evaluate extraction [--extractors heuristic,claude]

See evals/README.md for the protocol.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from difflib import SequenceMatcher
from math import log2
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, db, embeddings, emails, recommender
from .extract import ClaudeExtractor, HeuristicExtractor

EVAL_DIR = config.ROOT / "evals"

# What each variant switches off. All share candidate filtering, diversification and the clash penalty.
VARIANTS: dict[str, dict[str, float]] = {
    "chronological": {"TFIDF_WEIGHT": 0, "SEMANTIC_WEIGHT": 0, "TOPIC_BOOST": 0},  # soonest first, like a campus calendar
    "tfidf": {"SEMANTIC_WEIGHT": 0, "TOPIC_BOOST": 0},
    "embeddings": {"TFIDF_WEIGHT": 0, "TOPIC_BOOST": 0},
    "hybrid": {},
}
LABELS = {"2": "great fit", "1": "might go", "0": "not for me"}


# ================================================================ recommender

def event_key(e: dict) -> str:
    """Recurring events collapse to one card in the feed, so judge (and match) by title + organizer."""
    return f"{e['title'].strip().lower()}|{(e.get('organizer') or '').strip().lower()}"


@contextmanager
def variant(name: str):
    saved = {k: getattr(recommender, k) for k in VARIANTS[name]}
    try:
        for k, v in VARIANTS[name].items():
            setattr(recommender, k, v)
        yield
    finally:
        for k, v in saved.items():
            setattr(recommender, k, v)


def sandbox(conn: sqlite3.Connection) -> sqlite3.Connection:
    """In-memory copy of the database, so evaluation never writes to the real one."""
    if conn.in_transaction:  # sqlite's backup would wait on our own write lock forever
        raise RuntimeError("Commit or roll back before evaluating")
    mem = sqlite3.connect(":memory:", check_same_thread=False)
    conn.backup(mem)
    mem.row_factory = sqlite3.Row
    return mem


def available_variants() -> list[str]:
    return [v for v in VARIANTS if v != "embeddings" or embeddings.available()]


def rank(conn: sqlite3.Connection, interests: str, as_of: datetime, days: int, name: str, k: int) -> list[dict]:
    cur = conn.execute("INSERT INTO users (name, interests, inbox_token) VALUES ('eval', ?, ?)",
                       (interests, f"eval-{random.random()}"))
    uid = cur.lastrowid
    try:
        with variant(name):
            return recommender.recommend(conn, uid, days=days, limit=k, now=as_of)
    finally:
        conn.execute("DELETE FROM users WHERE id = ?", (uid,))


def load_profiles(eval_dir: Path = EVAL_DIR) -> dict:
    path = eval_dir / "profiles.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_profiles(profiles: dict, eval_dir: Path = EVAL_DIR) -> None:
    eval_dir.mkdir(parents=True, exist_ok=True)
    (eval_dir / "profiles.json").write_text(json.dumps(profiles, indent=2) + "\n", encoding="utf-8")


def load_judgments(eval_dir: Path = EVAL_DIR) -> dict[str, dict[str, int]]:
    """{profile: {event_key: label}}; later lines override earlier ones."""
    path = eval_dir / "judgments.jsonl"
    out: dict[str, dict[str, int]] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                j = json.loads(line)
                out.setdefault(j["profile"], {})[j["key"]] = int(j["label"])
    return out


def label(conn: sqlite3.Connection, profile: str, interests: str | None, days: int = 14, depth: int = 15,
          eval_dir: Path = EVAL_DIR, ask=input, out=print, as_of: datetime | None = None) -> int:
    """Interactively rate the union of every variant's top `depth` for this profile. Returns # labelled."""
    profiles = load_profiles(eval_dir)
    if profile in profiles:
        p = profiles[profile]
        if interests and interests != p["interests"]:
            raise SystemExit(f"Profile {profile!r} already exists with interests {p['interests']!r}")
    else:
        if not interests:
            raise SystemExit("New profile: pass --interests")
        # Pin the date: later evals rank the same window the labeller saw, even after the events pass.
        p = {"interests": interests, "as_of": db.iso(as_of or db.utcnow()), "days": days}
        profiles[profile] = p
        save_profiles(profiles, eval_dir)

    as_of = datetime.fromisoformat(p["as_of"])
    judged = load_judgments(eval_dir).get(profile, {})
    mem = sandbox(conn)
    pool, seen = [], set(judged)
    for name in available_variants():
        for e in rank(mem, p["interests"], as_of, p["days"], name, depth):
            if event_key(e) not in seen:
                seen.add(event_key(e))
                pool.append(e)
    random.Random(profile).shuffle(pool)  # don't let the labeller see which ranker proposed what

    tz = ZoneInfo(config.CAMPUS_TZ)
    out(f"\nProfile {profile!r}: \"{p['interests']}\" (as of {as_of.astimezone(tz):%b %d})")
    out(f"{len(pool)} events to rate, {len(judged)} already rated. 2 = great fit, 1 = might go, 0 = not for me, "
        "s = skip, q = quit\n")
    done = 0
    with (eval_dir / "judgments.jsonl").open("a", encoding="utf-8") as f:
        for i, e in enumerate(pool, 1):
            when = datetime.fromisoformat(e["start"]).astimezone(tz)
            desc = re.sub(r"\s+", " ", e.get("description") or "")[:240]
            out(f"[{i}/{len(pool)}] {e['title']}\n    {when:%a %b %d %I:%M %p} · {e.get('organizer') or ''}\n    {desc}")
            while (ans := ask("    rating> ").strip().lower()) not in ("0", "1", "2", "s", "q"):
                pass
            if ans == "q":
                break
            if ans == "s":
                continue
            f.write(json.dumps({"profile": profile, "key": event_key(e), "event_id": e["id"], "title": e["title"],
                                "label": int(ans), "labeled_at": db.iso(db.utcnow())}) + "\n")
            f.flush()
            done += 1
    return done


def ndcg(gains: list[int], ideal: list[int], k: int) -> float:
    dcg = sum((2 ** g - 1) / log2(i + 2) for i, g in enumerate(gains[:k]))
    idcg = sum((2 ** g - 1) / log2(i + 2) for i, g in enumerate(sorted(ideal, reverse=True)[:k]))
    return dcg / idcg if idcg else 0.0


def precision(gains: list[int], k: int) -> float:
    return sum(1 for g in gains[:k] if g >= 1) / k


def mrr(gains: list[int], k: int) -> float:
    return next((1 / (i + 1) for i, g in enumerate(gains[:k]) if g >= 1), 0.0)


def bootstrap_diff(a: list[float], b: list[float], n: int = 2000, seed: int = 0) -> tuple[float, float]:
    """95% CI of mean(a - b), resampling profiles."""
    rng = random.Random(seed)
    diffs = [x - y for x, y in zip(a, b)]
    means = sorted(sum(rng.choice(diffs) for _ in diffs) / len(diffs) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n) - 1]


def evaluate_recommender(conn: sqlite3.Connection, k: int = 10, eval_dir: Path = EVAL_DIR,
                         variants: list[str] | None = None) -> dict:
    profiles, judgments = load_profiles(eval_dir), load_judgments(eval_dir)
    names = variants or available_variants()
    mem = sandbox(conn)
    per: dict[str, dict[str, list[float]]] = {v: {"ndcg": [], "p": [], "mrr": [], "judged": []} for v in names}
    used = []
    for pid, p in profiles.items():
        labels = judgments.get(pid)
        if not labels or not any(labels.values()):
            continue  # a profile with no relevant events can't distinguish rankers
        used.append(pid)
        for v in names:
            ranked = rank(mem, p["interests"], datetime.fromisoformat(p["as_of"]), p["days"], v, k)
            gains = [labels.get(event_key(e), 0) for e in ranked]
            per[v]["ndcg"].append(ndcg(gains, list(labels.values()), k))
            per[v]["p"].append(precision(gains, k))
            per[v]["mrr"].append(mrr(gains, k))
            per[v]["judged"].append(sum(event_key(e) in labels for e in ranked[:k]) / k)
    mean = lambda xs: sum(xs) / len(xs) if xs else 0.0  # noqa: E731
    result = {"k": k, "profiles": used, "judgments": sum(len(judgments.get(p, {})) for p in used),
              "variants": {v: {m: mean(xs) for m, xs in per[v].items()} for v in names}, "hybrid_vs": {}}
    if "hybrid" in names and len(used) >= 2:
        for v in names:
            if v != "hybrid":
                result["hybrid_vs"][v] = bootstrap_diff(per["hybrid"]["ndcg"], per[v]["ndcg"])
    return result


def format_recommender(r: dict) -> str:
    k = r["k"]
    if not r["profiles"]:
        return ("No labelled profiles yet. Rate some events first:\n"
                '  python -m campusrec.evaluate label --profile <name> --interests "<what they like>"')
    lines = [f"Recommender eval: {len(r['profiles'])} profiles, {r['judgments']} judgments, k = {k}", "",
             f"| variant | NDCG@{k} | P@{k} | MRR@{k} | judged@{k} |", "|---|---|---|---|---|"]
    for v, m in r["variants"].items():
        lines.append(f"| {v} | {m['ndcg']:.3f} | {m['p']:.3f} | {m['mrr']:.3f} | {m['judged']:.2f} |")
    if r["hybrid_vs"]:
        lines += ["", f"Hybrid minus each variant, NDCG@{k}, 95% bootstrap CI over profiles:"]
        for v, (lo, hi) in r["hybrid_vs"].items():
            delta = r["variants"]["hybrid"]["ndcg"] - r["variants"][v]["ndcg"]
            lines.append(f"  vs {v}: {delta:+.3f} [{lo:+.3f}, {hi:+.3f}]" + ("" if lo > 0 or hi < 0 else "  (not significant)"))
    if r["variants"] and min(m["judged"] for m in r["variants"].values()) < 0.9:
        lines += ["", "Note: some top results are unjudged (counted as not relevant). Run `label` again to top up the pool."]
    return "\n".join(lines)


# ================================================================ extraction

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())).strip()


def _similar(a: str, b: str, threshold: float) -> bool:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return a == b
    return a in b or b in a or SequenceMatcher(None, a, b).ratio() >= threshold


def match_events(gold: list[dict], pred: list[dict]) -> list[tuple[dict, dict]]:
    """Pair predicted events with gold ones: same date, and a similar title or the same start time."""
    pairs, used = [], set()
    for g in gold:
        best, best_score = None, -1.0
        for j, p in enumerate(pred):
            if j in used or (p.get("start") or "")[:10] != g["start"][:10]:
                continue
            title_sim = SequenceMatcher(None, _norm(g["title"]), _norm(p.get("title", ""))).ratio()
            same_time = (p.get("start") or "")[:16] == g["start"][:16]
            if title_sim < 0.5 and not same_time:
                continue
            score = title_sim + same_time
            if score > best_score:
                best, best_score = j, score
        if best is not None:
            used.add(best)
            pairs.append((g, pred[best]))
    return pairs


def score_extraction(cases: list[tuple[list[dict], list[dict]]]) -> dict:
    n_gold = sum(len(g) for g, _ in cases)
    n_pred = sum(len(p) for _, p in cases)
    pairs = [pair for g, p in cases for pair in match_events(g, p)]
    with_end = [(g, p) for g, p in pairs if g.get("end")]
    acc = lambda ok, n: ok / n if n else 0.0  # noqa: E731
    precision_, recall_ = acc(len(pairs), n_pred), acc(len(pairs), n_gold)
    return {
        "emails": len(cases), "gold_events": n_gold, "predicted_events": n_pred,
        "precision": precision_, "recall": recall_,
        "f1": 2 * precision_ * recall_ / (precision_ + recall_) if precision_ + recall_ else 0.0,
        # field accuracy over gold events: an event the extractor missed counts as wrong
        "title": acc(sum(_similar(g["title"], p.get("title", ""), 0.8) for g, p in pairs), n_gold),
        "start": acc(sum(g["start"][:16] == (p.get("start") or "")[:16] for g, p in pairs), n_gold),
        "end": acc(sum(g["end"][:16] == (p.get("end") or "")[:16] for g, p in with_end),
                   sum(1 for g, _ in cases for e in g if e.get("end"))),
        "location": acc(sum(_similar(g.get("location", ""), p.get("location", ""), 0.7) for g, p in pairs), n_gold),
    }


def init_email_labels(eval_dir: Path = EVAL_DIR) -> int:
    """Add a blank entry to evals/emails/labels.json for every .eml that doesn't have one."""
    email_dir = eval_dir / "emails"
    path = email_dir / "labels.json"
    labels = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    added = 0
    for eml in sorted(email_dir.glob("*.eml")):
        if eml.name in labels:
            continue
        parsed = emails.parse_email(eml.read_bytes())
        labels[eml.name] = {"labeled": False, "subject": parsed.subject,
                            "sent": parsed.sent_at.astimezone(ZoneInfo(config.CAMPUS_TZ)).strftime("%Y-%m-%d %H:%M"),
                            "events": [{"title": "", "start": "YYYY-MM-DDTHH:MM", "end": "", "location": ""}]}
        added += 1
    email_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(labels, indent=2) + "\n", encoding="utf-8")
    return added


def evaluate_extraction(extractor_names: list[str], eval_dir: Path = EVAL_DIR) -> dict:
    email_dir = eval_dir / "emails"
    labels = json.loads((email_dir / "labels.json").read_text(encoding="utf-8"))
    labelled = {name: v["events"] for name, v in labels.items() if v.get("labeled")}
    makers = {"heuristic": HeuristicExtractor, "claude": ClaudeExtractor}
    results = {}
    for name in extractor_names:
        extractor = makers[name]()
        cases, errors, seconds = [], 0, 0.0
        for fname, gold in sorted(labelled.items()):
            parsed = emails.parse_email((email_dir / fname).read_bytes())
            t = time.perf_counter()
            try:
                pred = extractor.extract(parsed)
            except Exception:  # count it as extracting nothing, and report how often it happened
                pred, errors = [], errors + 1
            seconds += time.perf_counter() - t
            cases.append((gold, pred))
        results[name] = {**score_extraction(cases), "errors": errors,
                         "seconds_per_email": seconds / len(cases) if cases else 0.0}
    return results


def format_extraction(r: dict) -> str:
    if not r:
        return "No extractors run."
    n = next(iter(r.values()))["emails"]
    lines = [f"Extraction eval: {n} labelled emails", "",
             "| extractor | event P | event R | F1 | title | start | end | location | s/email | errors |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for name, m in r.items():
        lines.append(f"| {name} | {m['precision']:.2f} | {m['recall']:.2f} | {m['f1']:.2f} | {m['title']:.2f} | "
                     f"{m['start']:.2f} | {m['end']:.2f} | {m['location']:.2f} | {m['seconds_per_email']:.2f} | {m['errors']} |")
    lines += ["", "Field columns: share of gold events whose field the extractor got right (missed events count as wrong)."]
    return "\n".join(lines)


# ================================================================ CLI

def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(prog="python -m campusrec.evaluate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    lab = sub.add_parser("label", help="rate pooled candidates for a profile")
    lab.add_argument("--profile", required=True)
    lab.add_argument("--interests")
    lab.add_argument("--days", type=int, default=14)
    lab.add_argument("--depth", type=int, default=15)
    rec = sub.add_parser("recommender", help="NDCG / precision / MRR per ranking variant")
    rec.add_argument("--k", type=int, default=10)
    sub.add_parser("init-email-labels", help="add blank label entries for evals/emails/*.eml")
    ext = sub.add_parser("extraction", help="field accuracy per extractor")
    ext.add_argument("--extractors", default=None, help="comma list; default heuristic (+claude if a key is set)")
    args = ap.parse_args(argv)

    if args.cmd == "label":
        n = label(db.connect(), args.profile, args.interests, args.days, args.depth)
        print(f"\nSaved {n} ratings to {EVAL_DIR / 'judgments.jsonl'}")
    elif args.cmd == "recommender":
        print(format_recommender(evaluate_recommender(db.connect(), k=args.k)))
    elif args.cmd == "init-email-labels":
        print(f"Added {init_email_labels()} blank entries to {EVAL_DIR / 'emails' / 'labels.json'}")
    elif args.cmd == "extraction":
        import os
        names = args.extractors.split(",") if args.extractors else \
            ["heuristic"] + (["claude"] if os.environ.get("ANTHROPIC_API_KEY") else [])
        print(format_extraction(evaluate_extraction(names)))


if __name__ == "__main__":
    main(sys.argv[1:])
