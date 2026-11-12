"""Sentence embeddings for events, so "ML reading group" matches "neural network paper club".

Uses a small local model (all-MiniLM-L6-v2, ~90MB, CPU is fine). Vectors are cached in SQLite
keyed by a hash of the text, so re-ingesting an unchanged event costs nothing. If the model
isn't installed, available() is False and the recommender runs on TF-IDF alone.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import threading

import numpy as np

log = logging.getLogger(__name__)

MODEL_NAME = os.environ.get("CAMPUSREC_EMBED_MODEL", "all-MiniLM-L6-v2")
DIM = 384
_lock = threading.Lock()
_model = None
_unavailable = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS event_vectors (
    event_id  TEXT PRIMARY KEY,
    text_hash TEXT NOT NULL,
    vec       BLOB NOT NULL
);
"""


def available() -> bool:
    if os.environ.get("CAMPUSREC_EMBEDDINGS", "").lower() in ("0", "off", "false"):
        return False
    return _load() is not None


def _load():
    global _model, _unavailable
    if _model is not None or _unavailable:
        return _model
    with _lock:
        if _model is None and not _unavailable:
            try:
                from sentence_transformers import SentenceTransformer
                _model = SentenceTransformer(MODEL_NAME)
            except Exception as exc:  # not installed, or model download failed offline
                log.warning("embeddings unavailable (%s); falling back to TF-IDF only", exc)
                _unavailable = True
    return _model


def embed_texts(texts: list[str]) -> np.ndarray:
    model = _load()
    if model is None:
        raise RuntimeError("embedding model unavailable")
    if not texts:
        return np.zeros((0, DIM), dtype=np.float32)
    return np.asarray(model.encode(texts, normalize_embeddings=True, batch_size=64,
                                   show_progress_bar=False), dtype=np.float32)


def event_text(e: dict) -> str:
    parts = [e["title"]]
    if e.get("organizer"):
        parts.append(f"by {e['organizer']}")
    if e.get("topics"):
        parts.append(", ".join(e["topics"]))
    if e.get("description"):
        parts.append(e["description"][:600])
    return ". ".join(parts)


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def vectors_for(conn: sqlite3.Connection, events: list[dict]) -> np.ndarray | None:
    """Row i is the unit vector for events[i]. Computes and caches anything missing."""
    if not events or not available():
        return None
    conn.executescript(SCHEMA)
    ids = [e["id"] for e in events]
    texts = [event_text(e) for e in events]
    hashes = [_hash(t) for t in texts]

    cached: dict[str, tuple[str, bytes]] = {}
    for i in range(0, len(ids), 900):  # SQLite parameter limit
        chunk = ids[i:i + 900]
        for r in conn.execute(
            f"SELECT event_id, text_hash, vec FROM event_vectors WHERE event_id IN ({','.join('?' * len(chunk))})", chunk
        ):
            cached[r["event_id"]] = (r["text_hash"], r["vec"])

    out = np.zeros((len(events), DIM), dtype=np.float32)
    missing = []
    for i, (eid, h) in enumerate(zip(ids, hashes)):
        hit = cached.get(eid)
        if hit and hit[0] == h:
            out[i] = np.frombuffer(hit[1], dtype=np.float32)
        else:
            missing.append(i)

    if missing:
        vecs = embed_texts([texts[i] for i in missing])
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO event_vectors (event_id, text_hash, vec) VALUES (?, ?, ?)",
                [(ids[i], hashes[i], vecs[k].tobytes()) for k, i in enumerate(missing)],
            )
        for k, i in enumerate(missing):
            out[i] = vecs[k]
    return out


def warm_cache(conn: sqlite3.Connection, events: list[dict]) -> int:
    """Embed anything new after an ingest so the first request isn't slow. Returns rows computed."""
    if not available():
        return 0
    conn.executescript(SCHEMA)
    before = conn.execute("SELECT COUNT(*) FROM event_vectors").fetchone()[0]
    vectors_for(conn, events)
    return conn.execute("SELECT COUNT(*) FROM event_vectors").fetchone()[0] - before
