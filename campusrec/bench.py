"""Performance numbers: ranking latency per request, and how long an ingest takes.

  python -m campusrec.bench                 # ranking latency on the current database
  python -m campusrec.bench --ingest        # also time a full ingest (hits the live sources)

Ranking is measured in-process (no HTTP), on an in-memory copy of the database, for synthetic
students built from evals/personas.json, each ranked several times after a warm-up.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

from . import config, db, embeddings, evaluate, ingest, recommender


def percentile(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    i = (len(xs) - 1) * p
    lo, hi = int(i), min(int(i) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (i - lo)


def personas() -> list[str]:
    data = json.loads((config.ROOT / "evals" / "personas.json").read_text(encoding="utf-8"))
    return [v for k, v in data.items() if not k.startswith("_")]


def ranking_latency(conn, repeats: int = 10, days: int = 14) -> dict:
    mem = evaluate.sandbox(conn)
    now = db.utcnow()
    candidates = mem.execute("SELECT COUNT(*) FROM events WHERE end > ? AND start < ? AND is_private = 0",
                             (db.iso(now), db.iso(now + timedelta(days=days)))).fetchone()[0]
    uids = [mem.execute("INSERT INTO users (name, interests, inbox_token) VALUES ('bench', ?, ?)",
                        (p, f"bench-{i}")).lastrowid for i, p in enumerate(personas())]
    for uid in uids:  # warm-up: model load, embedding cache, first-call costs
        recommender.recommend(mem, uid, days=days, now=now)
    times = []
    for _ in range(repeats):
        for uid in uids:
            t = time.perf_counter()
            recommender.recommend(mem, uid, days=days, now=now)
            times.append((time.perf_counter() - t) * 1000)
    return {"requests": len(times), "candidates": candidates, "p50_ms": percentile(times, .5),
            "p95_ms": percentile(times, .95), "p99_ms": percentile(times, .99), "mean_ms": statistics.mean(times)}


def ingest_timing() -> dict:
    """Full ingest into a throwaway copy of the database, so the real one isn't touched."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "bench.db"
        if config.DB_PATH.exists():
            shutil.copy(config.DB_PATH, path)
        conn = db.connect(path)
        t = time.perf_counter()
        result = ingest.run(conn)
        result["total_seconds"] = round(time.perf_counter() - t, 1)
        conn.close()
        return result


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(prog="python -m campusrec.bench")
    ap.add_argument("--repeats", type=int, default=10)
    ap.add_argument("--ingest", action="store_true", help="also time a full ingest from the live sources")
    args = ap.parse_args(argv)
    conn = db.connect()

    modes = [("hybrid (with embeddings)", None)] if embeddings.available() else []
    modes.append(("TF-IDF + topics only", "off"))
    print(f"Ranking latency, {len(personas())} synthetic students x {args.repeats} runs, 14-day window\n")
    print("| mode | candidates | p50 ms | p95 ms | p99 ms |\n|---|---|---|---|---|")
    for label, env in modes:
        old = os.environ.get("CAMPUSREC_EMBEDDINGS")
        if env:
            os.environ["CAMPUSREC_EMBEDDINGS"] = env
        try:
            r = ranking_latency(conn, args.repeats)
        finally:
            if env:
                if old is None:
                    os.environ.pop("CAMPUSREC_EMBEDDINGS", None)
                else:
                    os.environ["CAMPUSREC_EMBEDDINGS"] = old
        print(f"| {label} | {r['candidates']} | {r['p50_ms']:.0f} | {r['p95_ms']:.0f} | {r['p99_ms']:.0f} |")

    if args.ingest:
        r = ingest_timing()
        print("\nIngest:", json.dumps(r, indent=2))


if __name__ == "__main__":
    main(sys.argv[1:])
