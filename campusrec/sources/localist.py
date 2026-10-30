"""Cornell's official university calendar (events.cornell.edu), a public Localist JSON API."""
from datetime import datetime, timedelta

import httpx

from .. import config
from ..db import iso
from . import dedupe_key

SOURCE = "localist"


def fetch(client: httpx.Client, days: int = config.HORIZON_DAYS, max_pages: int = 80) -> list[dict]:
    raw, page = [], 1
    while True:
        r = client.get(f"{config.LOCALIST_API}/events", params={"days": days, "pp": 100, "page": page})
        r.raise_for_status()
        data = r.json()
        raw.extend(item["event"] for item in data.get("events", []))
        if not data.get("page", {}).get("next_page") or page >= max_pages:
            return raw
        page += 1


def normalize(raw: list[dict], now: datetime) -> list[dict]:
    out: dict[str, dict] = {}
    for e in raw:
        if e.get("status") not in (None, "live") or e.get("private"):
            continue
        filters = e.get("filters") or {}
        departments = [d["name"] for d in filters.get("departments", [])]
        categories = [
            f["name"] for key, values in filters.items() if key != "departments" for f in values
        ] + list(e.get("keywords") or []) + list(e.get("tags") or [])

        location = ", ".join(x for x in (e.get("location_name"), e.get("room_number")) if x)
        if e.get("experience") == "virtual":
            location = "Online"

        for wrapper in e.get("event_instances") or []:
            inst = wrapper["event_instance"]
            start = datetime.fromisoformat(inst["start"])
            all_day = bool(inst.get("all_day"))
            if inst.get("end"):
                end = datetime.fromisoformat(inst["end"])
            else:
                end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
            if end < now:
                continue
            start_iso = iso(start)
            out[str(inst["id"])] = {
                "id": f"{SOURCE}:{inst['id']}",
                "source": SOURCE,
                "title": e["title"].strip(),
                "description": (e.get("description_text") or "").strip(),
                "start": start_iso,
                "end": iso(end),
                "all_day": int(all_day),
                "location": location or None,
                "organizer": departments[0] if departments else None,
                "categories": sorted(set(categories)),
                "url": e.get("localist_url") or e.get("url"),
                "image_url": e.get("photo_url"),
                "is_free": None if e.get("free") is None else int(bool(e["free"])),
                "is_private": 0,
                "popularity": float(inst.get("ranking") or 0),
                "dedupe_key": dedupe_key(e["title"], start_iso),
            }
    return list(out.values())
