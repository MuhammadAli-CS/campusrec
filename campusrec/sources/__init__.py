"""Event sources. Each module exposes fetch(client) -> raw and normalize(raw, now) -> list[event dict]."""
import re


def dedupe_key(title: str, start_iso: str) -> str:
    """Same event cross-posted to several platforms: normalized title + start date."""
    norm = re.sub(r"[^a-z0-9]+", "", title.lower())
    return f"{norm}|{start_iso[:10]}"
