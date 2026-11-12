"""HTTP API + static web app. Run: uvicorn campusrec.api:app --reload"""
import hmac
import json
import threading
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import calendar_sync, config, db, digest, emails, embeddings, export, ingest, recommender, scheduler
from .taxonomy import TOPICS


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.connect().close()  # create schema
    # Load the embedding model off the request path; first recommendation would otherwise take ~10s.
    threading.Thread(target=embeddings.available, daemon=True).start()
    scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(title="CampusRec", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=config.WEB_DIR), name="static")


def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


class UserIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    interests: str = Field(default="", max_length=2000)


class UserPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    interests: str | None = Field(default=None, max_length=2000)
    email: str | None = Field(default=None, max_length=200)
    digest_enabled: bool | None = None


class CalendarIn(BaseModel):
    url: str | None = None
    ics_text: str | None = Field(default=None, max_length=10_000_000)


class FeedbackIn(BaseModel):
    event_id: str
    kind: Literal["interested", "going", "attended", "dismissed"]


class EmailIn(BaseModel):
    raw: str = Field(min_length=1, max_length=2_000_000)


def _inbox_address(token: str) -> str | None:
    base = config.INBOX_ADDRESS
    if not base or "@" not in base:
        return None
    local, domain = base.split("@", 1)
    return f"{local}+{token}@{domain}"


def _user_or_404(conn, user_id: int) -> dict:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "User not found")
    user = dict(row)
    user["busy_blocks"] = conn.execute("SELECT COUNT(*) FROM busy WHERE user_id = ?", (user_id,)).fetchone()[0]
    user["inbox_address"] = _inbox_address(user["inbox_token"])
    return user


@app.get("/")
def index():
    return FileResponse(config.WEB_DIR / "index.html")


@app.get("/api/status")
def status(conn=Depends(get_conn)):
    counts = {r["source"]: r["n"] for r in conn.execute(
        "SELECT source, COUNT(*) AS n FROM events WHERE end > ? GROUP BY source", (db.iso(db.utcnow()),))}
    runs = [dict(r) for r in conn.execute(
        "SELECT source, MAX(ran_at) AS ran_at, count, error FROM ingest_runs GROUP BY source")]
    return {"upcoming_events": counts, "last_runs": runs, "semantic_matching": embeddings.available(),
            "scheduler": {**scheduler.state, "enabled": config.SCHEDULER_ENABLED},
            "digest_email_configured": bool(config.SMTP_HOST)}


@app.get("/api/topics")
def list_topics(conn=Depends(get_conn)):
    """Canonical topics with how many upcoming events carry each."""
    counts = {t: 0 for t in TOPICS}
    for (topics,) in conn.execute("SELECT topics FROM events WHERE end > ? AND is_private = 0",
                                  (db.iso(db.utcnow()),)):
        for t in json.loads(topics or "[]"):
            if t in counts:
                counts[t] += 1
    return [{"topic": t, "count": n} for t, n in counts.items()]


@app.get("/api/events/{event_id}.ics")
def event_ics(event_id: str, conn=Depends(get_conn)):
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Event not found")
    body = export.event_to_ics([db.row_to_event(row)])
    return Response(body, media_type="text/calendar",
                    headers={"Content-Disposition": f'attachment; filename="{event_id.replace(":", "-")}.ics"'})


@app.post("/api/ingest")
def run_ingest(conn=Depends(get_conn)):
    return ingest.run(conn)


@app.get("/api/events")
def search_events(q: str = "", days: int = 14, limit: int = 50, user_id: int | None = None,
                  conn=Depends(get_conn)):
    now = db.utcnow()
    visible, visible_params = db.visible_to(user_id)
    sql = f"SELECT * FROM events WHERE end > ? AND start < ? AND is_private = 0 AND {visible}"
    params: list = [db.iso(now), db.iso(now + timedelta(days=days)), *visible_params]
    for term in q.split()[:8]:
        sql += " AND (title LIKE ? OR description LIKE ? OR organizer LIKE ? OR categories LIKE ?)"
        params += [f"%{term}%"] * 4
    sql += " ORDER BY start LIMIT ?"
    params.append(min(limit, 200))
    return _with_calendar_links([db.row_to_event(r) for r in conn.execute(sql, params)])


@app.post("/api/users")
def create_user(body: UserIn, conn=Depends(get_conn)):
    with conn:
        cur = conn.execute(
            "INSERT INTO users (name, interests, created_at, inbox_token) VALUES (?, ?, ?, ?)",
            (body.name.strip(), body.interests.strip(), db.iso(db.utcnow()), db.new_inbox_token()))
    return _user_or_404(conn, cur.lastrowid)


@app.get("/api/users/{user_id}")
def get_user(user_id: int, conn=Depends(get_conn)):
    return _user_or_404(conn, user_id)


@app.patch("/api/users/{user_id}")
def update_user(user_id: int, body: UserPatch, conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    fields = body.model_dump(exclude_none=True)
    if "email" in fields:
        fields["email"] = fields["email"].strip()
        if fields["email"] and ("@" not in fields["email"] or " " in fields["email"]):
            raise HTTPException(400, "That doesn't look like an email address")
    if "digest_enabled" in fields:
        fields["digest_enabled"] = int(fields["digest_enabled"])
    if fields:
        with conn:
            conn.execute(f"UPDATE users SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                         (*fields.values(), user_id))
    return _user_or_404(conn, user_id)


@app.post("/api/users/{user_id}/calendar")
def connect_calendar(user_id: int, body: CalendarIn, conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    if not body.url and not body.ics_text:
        raise HTTPException(400, "Provide a calendar link or .ics file contents")
    try:
        text = calendar_sync.fetch_ics(body.url) if body.url else body.ics_text
        blocks = calendar_sync.busy_blocks(text)
    except calendar_sync.CalendarError as exc:
        raise HTTPException(400, str(exc))
    calendar_sync.save_busy(conn, user_id, blocks)
    with conn:
        conn.execute("UPDATE users SET calendar_url = ? WHERE id = ?", (body.url, user_id))
    return {"busy_blocks": len(blocks)}


@app.delete("/api/users/{user_id}/calendar")
def disconnect_calendar(user_id: int, conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    calendar_sync.save_busy(conn, user_id, [])
    with conn:
        conn.execute("UPDATE users SET calendar_url = NULL WHERE id = ?", (user_id,))
    return {"busy_blocks": 0}


def _with_calendar_links(events: list[dict]) -> list[dict]:
    for e in events:
        e["google_calendar_url"] = export.google_calendar_url(e)
        e["ics_url"] = f"/api/events/{e['id']}.ics"
    return events


@app.get("/api/users/{user_id}/recommendations")
def recommendations(user_id: int, days: int = 14, limit: int = 30, include_private: bool = False,
                    topics: list[str] = Query(default=[]), conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    recs = recommender.recommend(conn, user_id, days=max(1, min(days, config.HORIZON_DAYS)),
                                 limit=max(1, min(limit, 100)), include_private=include_private,
                                 topics=[t for t in topics if t in TOPICS] or None)
    return _with_calendar_links(recs)


@app.get("/api/users/{user_id}/plans")
def plans(user_id: int, conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    return _with_calendar_links(recommender.plans(conn, user_id))


@app.get("/api/users/{user_id}/digest", response_class=HTMLResponse)
def digest_preview(user_id: int, conn=Depends(get_conn)):
    """The weekly email as it would be sent right now."""
    _user_or_404(conn, user_id)
    return digest.build(conn, user_id)["html"]


@app.get("/api/users/{user_id}/plans.ics")
def plans_ics(user_id: int, conn=Depends(get_conn)):
    """Everything they're going to, as one calendar file (subscribe to this URL)."""
    user = _user_or_404(conn, user_id)
    body = export.event_to_ics(recommender.plans(conn, user_id), calendar_name=f"CampusRec: {user['name']}")
    return Response(body, media_type="text/calendar")


@app.post("/api/users/{user_id}/feedback")
def add_feedback(user_id: int, body: FeedbackIn, conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    if conn.execute("SELECT 1 FROM events WHERE id = ?", (body.event_id,)).fetchone() is None:
        raise HTTPException(404, "Event not found")
    with conn:
        conn.execute("INSERT OR REPLACE INTO feedback VALUES (?, ?, ?, ?)",
                     (user_id, body.event_id, body.kind, db.iso(db.utcnow())))
    return {"ok": True}


@app.post("/api/users/{user_id}/emails")
def add_email(user_id: int, body: EmailIn, conn=Depends(get_conn)):
    """Paste an announcement (full email source or just the text); its events go to this student."""
    _user_or_404(conn, user_id)
    return emails.process(conn, emails.message_from_text(body.raw), user_id=user_id)


@app.get("/api/users/{user_id}/emails")
def list_emails(user_id: int, conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    return [dict(r) for r in conn.execute(
        "SELECT subject, list_name, received_at, status, events, error, extractor FROM email_messages "
        "WHERE user_id = ? ORDER BY received_at DESC LIMIT 30", (user_id,))]


@app.post("/api/inbound/email")
async def inbound_email(request: Request, token: str = "", conn=Depends(get_conn)):
    """Webhook for an email provider that posts the raw MIME message as the request body."""
    if not config.INBOUND_SECRET:
        raise HTTPException(503, "Inbound email is not configured (set CAMPUSREC_INBOUND_SECRET)")
    if not hmac.compare_digest(token, config.INBOUND_SECRET):
        raise HTTPException(403, "Bad token")
    raw = await request.body()
    if not raw:
        raise HTTPException(400, "Empty body")
    return await run_in_threadpool(emails.process, conn, raw)


@app.delete("/api/users/{user_id}/feedback/{event_id}")
def remove_feedback(user_id: int, event_id: str, conn=Depends(get_conn)):
    with conn:
        conn.execute("DELETE FROM feedback WHERE user_id = ? AND event_id = ?", (user_id, event_id))
    return {"ok": True}
