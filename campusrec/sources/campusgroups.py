"""Cornell CampusGroups (student clubs) via its public school-wide ICS feed.

The feed needs no login, but it hides most locations behind sign-in
("Sign in to download the location"); we store those as unknown and link to the RSVP page.
"""
import re
from datetime import datetime, timedelta

import httpx

from .. import config, ics
from ..db import iso
from . import dedupe_key

SOURCE = "campusgroups"
MAX_DURATION = timedelta(days=7)


def fetch(client: httpx.Client) -> str:
    r = client.get(config.CAMPUSGROUPS_ICS)
    r.raise_for_status()
    return r.text


def normalize(raw: str, now: datetime, horizon_days: int = config.HORIZON_DAYS) -> list[dict]:
    root = ics.parse(raw)
    out: dict[str, dict] = {}
    for occ in ics.expand(root, now, now + timedelta(days=horizon_days)):
        ev = occ.event
        # Months-long "events" are waivers, forms and membership drives, not things to attend.
        if occ.end - occ.start > MAX_DURATION:
            continue
        event_types, tags = [], []
        for p in ev.get_all("CATEGORIES"):
            kind = p.params.get("X-CG-CATEGORY", "")
            values = [v.strip() for v in ics.unescape(p.value).split(",") if v.strip()]
            if kind == "event_type":
                event_types += values
            elif kind == "event_tags":
                tags += values

        url = ev.text("URL")
        m = re.search(r"[?&]id=(\d+)", url)
        source_id = m.group(1) if m else occ.uid
        # Recurring club meetings share an RSVP id; keep instances distinct.
        source_id = f"{source_id}-{occ.start.strftime('%Y%m%dT%H%M')}"

        location = ev.text("LOCATION")
        if not location or "sign in" in location.lower():
            location = None

        description = ev.text("DESCRIPTION").split("\n---\nEvent Details:")[0].strip()
        organizer = (ev.get("ORGANIZER").params.get("CN") if ev.get("ORGANIZER") else None) or None
        title = occ.summary.strip()
        start_iso = iso(occ.start)
        lowered = (title + " " + description).lower()

        out[source_id] = {
            "id": f"{SOURCE}:{source_id}",
            "source": SOURCE,
            "title": title,
            "description": description,
            "start": start_iso,
            "end": iso(occ.end),
            "all_day": int(occ.all_day),
            "location": location,
            "organizer": organizer,
            "categories": sorted(set(event_types + tags)),
            "url": url or None,
            "image_url": None,
            "is_free": 1 if re.search(r"\bfree\b", lowered) else None,
            "is_private": int(any(t.lower().startswith("private") for t in event_types)),
            "popularity": 0.0,
            "dedupe_key": dedupe_key(title, start_iso),
        }
    return list(out.values())
