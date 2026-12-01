"""The weekly "your week at Cornell" email.

Students don't check websites; this is how most of them will actually see recommendations.
build() renders the HTML, send() emails it over SMTP, send_due() is what the scheduler calls.

Run: python -m campusrec.digest preview <user_id> [out.html]
     python -m campusrec.digest send <user_id>
     python -m campusrec.digest send-due
"""
from __future__ import annotations

import logging
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from jinja2 import Environment, select_autoescape

from . import config, db, export, mailer, metrics, recommender

log = logging.getLogger(__name__)

DIGEST_DAYS = 7
DIGEST_PICKS = 8
# Local campus time the weekly email goes out: Sunday 6pm, before the week starts.
DIGEST_WEEKDAY = int(os.environ.get("CAMPUSREC_DIGEST_WEEKDAY", "6"))
DIGEST_HOUR = int(os.environ.get("CAMPUSREC_DIGEST_HOUR", "18"))

TEMPLATE = """\
<!doctype html>
<html><head><meta charset="utf-8"><title>{{ title }}</title></head>
<body style="margin:0;background:#f6f5f3;font-family:-apple-system,Segoe UI,Roboto,sans-serif;color:#1d1b19">
<div style="max-width:600px;margin:0 auto;padding:24px 16px">
  <div style="font-size:13px;color:#6b6560;margin-bottom:4px">CampusRec · {{ week_label }}</div>
  <h1 style="font-size:22px;margin:0 0 16px">{{ title }}</h1>

  {% if plans %}
  <h2 style="font-size:15px;margin:20px 0 8px;color:#b31b1b;text-transform:uppercase;letter-spacing:.04em">You're going to</h2>
  {% for e in plans %}{{ card(e, true) }}{% endfor %}
  {% endif %}

  <h2 style="font-size:15px;margin:20px 0 8px;color:#b31b1b;text-transform:uppercase;letter-spacing:.04em">Picked for you</h2>
  {% if picks %}
    {% for e in picks %}{{ card(e, false) }}{% endfor %}
  {% else %}
    <p style="color:#6b6560">Nothing matched this week. Add a few interests on your profile and we'll do better.</p>
  {% endif %}

  <p style="font-size:12px;color:#6b6560;margin-top:28px">
    You get this every week because you turned on the digest in CampusRec.
    <a href="{{ link(app_url) }}" style="color:#6b6560">Open CampusRec</a> to change your interests or turn it off.
  </p>
  {% if pixel %}<img src="{{ pixel }}" width="1" height="1" alt="" style="display:block;border:0">{% endif %}
</div>
</body></html>
"""

CARD = """\
{% macro card(e, going) -%}
<div style="background:#fff;border:1px solid #e4e0db;border-radius:12px;padding:14px;margin-bottom:10px{% if e.conflicts %};border-color:#9a5b00{% endif %}">
  <div style="font-size:12px;color:#6b6560">{{ e.when }}</div>
  <div style="font-size:16px;font-weight:650;margin:2px 0"><a href="{{ link(e.url or app_url) }}" style="color:#1d1b19;text-decoration:none">{{ e.title }}</a></div>
  <div style="font-size:13px;color:#6b6560">{{ [e.organizer, e.location] | select | join(' · ') }}</div>
  {% if e.reasons and not going %}<div style="font-size:12px;color:#1f7a4d;margin-top:6px">{{ e.reasons[:2] | join(' · ') }}</div>{% endif %}
  {% if e.conflicts %}<div style="font-size:12px;color:#9a5b00;margin-top:6px">Clashes with {{ e.conflicts[0].summary }}</div>{% endif %}
  <div style="margin-top:8px;font-size:12px"><a href="{{ link(e.google_calendar_url) }}" style="color:#b31b1b">Add to Google Calendar</a></div>
</div>
{%- endmacro %}
"""

_env = Environment(autoescape=select_autoescape(["html"]))
_template = _env.from_string(CARD + TEMPLATE)


def _when(e: dict, tz: ZoneInfo) -> str:
    start = datetime.fromisoformat(e["start"]).astimezone(tz)
    if e.get("all_day"):
        return start.strftime("%a %b %d · all day")
    end = datetime.fromisoformat(e["end"]).astimezone(tz)
    return f"{start:%a %b %d · %I:%M %p} – {end:%I:%M %p}".replace(" 0", " ")


def build(conn: sqlite3.Connection, user_id: int, now: datetime | None = None, token: str | None = None) -> dict:
    """Returns {"subject", "html", "picks", "plans"} for one student's coming week. With a `token`
    (a sent email), links are wrapped to count clicks and a pixel counts opens; previews have neither."""
    now = now or db.utcnow()
    tz = ZoneInfo(config.CAMPUS_TZ)
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        raise KeyError(user_id)

    picks = recommender.recommend(conn, user_id, days=DIGEST_DAYS, limit=DIGEST_PICKS, now=now)
    week_end = db.iso(now + timedelta(days=DIGEST_DAYS))
    plans = [e for e in recommender.plans(conn, user_id, now=now) if e["start"] < week_end]
    for e in picks + plans:
        e["when"] = _when(e, tz)
        e["google_calendar_url"] = export.google_calendar_url(e)

    first = (user["name"] or "there").split()[0]
    title = f"Your week at Cornell, {first}"
    local = now.astimezone(tz)
    link = (lambda url: metrics.tracked_link(conn, token, url)) if token else (lambda url: url)
    html = _template.render(title=title, picks=picks, plans=plans, app_url=config.APP_URL,
                            week_label=f"Week of {local:%b %d}", link=link,
                            pixel=metrics.open_pixel_url(token) if token else None)
    subject = f"{title}: {picks[0]['title']}" if picks else title
    if len(subject) > 90:
        subject = subject[:87] + "…"
    return {"subject": subject, "html": html, "picks": picks, "plans": plans}


def send(conn: sqlite3.Connection, user_id: int, now: datetime | None = None) -> dict:
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        raise KeyError(user_id)
    if not user["email"]:
        raise ValueError("User has no email address")
    metrics.ensure_schema(conn)
    token = metrics.new_digest_token()
    d = build(conn, user_id, now, token=token)
    mailer.send_email(user["email"], d["subject"], d["html"],
                      "Your weekly CampusRec digest. Open this email in an HTML mail client.")
    with conn:
        conn.execute("INSERT INTO digests (user_id, sent_at, picks, token) VALUES (?, ?, ?, ?)",
                     (user_id, db.iso(now or db.utcnow()), len(d["picks"]), token))
    return {"to": user["email"], "subject": d["subject"], "picks": len(d["picks"])}


def due_users(conn: sqlite3.Connection, now: datetime | None = None) -> list[int]:
    """Students who opted in, have an email, it's digest time locally, and none sent this week."""
    now = now or db.utcnow()
    local = now.astimezone(ZoneInfo(config.CAMPUS_TZ))
    if local.weekday() != DIGEST_WEEKDAY or local.hour < DIGEST_HOUR:
        return []
    since = db.iso(now - timedelta(days=6))
    rows = conn.execute(
        "SELECT id FROM users WHERE digest_enabled = 1 AND email IS NOT NULL AND email != '' "
        "AND id NOT IN (SELECT user_id FROM digests WHERE sent_at > ?)", (since,))
    return [r["id"] for r in rows]


def send_due(conn: sqlite3.Connection, now: datetime | None = None) -> list[dict]:
    results = []
    for uid in due_users(conn, now):
        try:
            results.append(send(conn, uid, now))
        except Exception as exc:  # one bad address shouldn't stop the rest
            log.exception("digest failed for user %s", uid)
            results.append({"user_id": uid, "error": str(exc)})
    return results


def main(argv: list[str]) -> None:
    logging.basicConfig(level=logging.INFO)
    conn = db.connect()
    cmd = argv[0] if argv else "help"
    if cmd == "preview" and len(argv) >= 2:
        d = build(conn, int(argv[1]))
        out = argv[2] if len(argv) > 2 else None
        if out:
            with open(out, "w", encoding="utf-8") as f:
                f.write(d["html"])
            print(f"wrote {out}: {d['subject']}")
        else:
            print(d["html"])
    elif cmd == "send" and len(argv) >= 2:
        print(send(conn, int(argv[1])))
    elif cmd == "send-due":
        for r in send_due(conn):
            print(r)
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
