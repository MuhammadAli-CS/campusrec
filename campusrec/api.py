"""HTTP API + static web app. Run: uvicorn campusrec.api:app --reload"""
import hmac
import json
import threading
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Literal
from urllib.parse import urlencode

import httpx

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import (auth, calendar_sync, config, db, digest, emails, embeddings, export, google_calendar, ingest,
               mailer, metrics, recommender, scheduler)
from .taxonomy import TOPICS

SESSION_COOKIE = "campusrec_session"


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = db.connect()  # create schema
    auth.ensure_schema(conn)
    google_calendar.ensure_schema(conn)
    metrics.ensure_schema(conn)
    conn.close()
    # Load the embedding model off the request path; first recommendation would otherwise take ~10s.
    threading.Thread(target=embeddings.available, daemon=True).start()
    scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(title="CampusRec", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=config.WEB_DIR), name="static")


@app.middleware("http")
async def revalidate_app_files(request: Request, call_next):
    """Make browsers check for a newer page/script/stylesheet on every load, so an update never
    shows up half-applied (new HTML with an old cached stylesheet). Unchanged files still come back
    as a cheap 304 thanks to their ETag."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


def current_user(request: Request, conn=Depends(get_conn)):
    """The signed-in user's row, or None."""
    return auth.user_for_session(conn, request.cookies.get(SESSION_COOKIE))


def require_user(me=Depends(current_user)):
    if me is None:
        raise HTTPException(401, "Sign in first")
    return me


def require_owner(user_id: int, me=Depends(require_user)) -> int:
    """Per-user routes may only be called by that user."""
    if me["id"] != user_id:
        raise HTTPException(403, "That's not your account")
    return user_id


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(SESSION_COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=config.APP_URL.startswith("https://"), path="/")


class SignupIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=80)
    interests: str = Field(default="", max_length=2000)


class LoginIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(min_length=1, max_length=200)


class PasswordIn(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)


class ForgotIn(BaseModel):
    email: str = Field(max_length=200)


class ResetIn(BaseModel):
    token: str = Field(min_length=1, max_length=200)
    new: str = Field(max_length=200)


RESET_EMAIL = """\
<p>Someone asked to reset the password for your CampusRec account.</p>
<p><a href="{link}" style="display:inline-block;background:#b31b1b;color:#fff;padding:10px 16px;border-radius:8px;text-decoration:none">Choose a new password</a></p>
<p style="color:#6b6560;font-size:13px">The link works for one hour. If this wasn't you, ignore this email; your password hasn't changed.</p>
"""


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
    user.pop("password_hash", None)
    user["busy_blocks"] = conn.execute(
        "SELECT COUNT(*) FROM busy WHERE user_id = ? AND source = 'ical'", (user_id,)).fetchone()[0]
    user["google"] = google_calendar.status(conn, user_id)
    user["inbox_address"] = _inbox_address(user["inbox_token"])
    user["plans_feed_url"] = f"{config.APP_URL}/api/users/{user_id}/plans.ics?key={user['inbox_token']}"
    return user


@app.get("/")
def index():
    return FileResponse(config.WEB_DIR / "index.html")


@app.get("/privacy")
def privacy():
    return FileResponse(config.WEB_DIR / "privacy.html")


# A transparent 1x1 GIF.
PIXEL = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b")


@app.get("/d/{token}/o.gif")
def digest_opened(token: str, conn=Depends(get_conn)):
    metrics.record_open(conn, token)
    return Response(PIXEL, media_type="image/gif", headers={"Cache-Control": "no-store"})


@app.get("/d/{token}/c")
def digest_clicked(token: str, u: str = "", s: str = "", conn=Depends(get_conn)):
    target = metrics.record_click(conn, token, u, s)
    # An unsigned or altered link goes home instead, so this can't be used to redirect people anywhere.
    return RedirectResponse(target or "/", status_code=302)


@app.get("/api/admin/stats")
def admin_stats(me=Depends(require_user), conn=Depends(get_conn)):
    if (me["email"] or "").lower() not in config.ADMIN_EMAILS:
        raise HTTPException(403, "Admins only")
    return metrics.report(conn)


@app.get("/api/status")
def status(conn=Depends(get_conn)):
    counts = {r["source"]: r["n"] for r in conn.execute(
        "SELECT source, COUNT(*) AS n FROM events WHERE end > ? GROUP BY source", (db.iso(db.utcnow()),))}
    runs = [dict(r) for r in conn.execute(
        "SELECT source, MAX(ran_at) AS ran_at, count, error FROM ingest_runs GROUP BY source")]
    return {"upcoming_events": counts, "last_runs": runs, "semantic_matching": embeddings.available(),
            "scheduler": {**scheduler.state, "enabled": config.SCHEDULER_ENABLED},
            "digest_email_configured": mailer.configured(),
            "google_calendar_configured": google_calendar.configured()}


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


@app.get("/api/events/{event_id}")
def get_event(event_id: str, me=Depends(current_user), conn=Depends(get_conn)):
    """One event, for the detail view and shareable links. Club-email events stay with their recipients."""
    visible, visible_params = db.visible_to(me["id"] if me else None)
    row = conn.execute(f"SELECT * FROM events WHERE id = ? AND {visible}", (event_id, *visible_params)).fetchone()
    if row is None or (row["is_private"] and me is None):
        raise HTTPException(404, "Event not found")
    e = db.row_to_event(row)
    if me:
        fb = conn.execute("SELECT kind FROM feedback WHERE user_id = ? AND event_id = ?", (me["id"], event_id)).fetchone()
        e["feedback"] = fb["kind"] if fb else None
    return _with_calendar_links([e])[0]


@app.post("/api/ingest")
def run_ingest(_me=Depends(require_user), conn=Depends(get_conn)):
    return ingest.run(conn)


@app.get("/api/events")
def search_events(q: str = "", days: int = 14, limit: int = 50, me=Depends(current_user),
                  conn=Depends(get_conn)):
    now = db.utcnow()
    visible, visible_params = db.visible_to(me["id"] if me else None)
    sql = f"SELECT * FROM events WHERE end > ? AND start < ? AND is_private = 0 AND {visible}"
    params: list = [db.iso(now), db.iso(now + timedelta(days=days)), *visible_params]
    for term in q.split()[:8]:
        sql += " AND (title LIKE ? OR description LIKE ? OR organizer LIKE ? OR categories LIKE ?)"
        params += [f"%{term}%"] * 4
    sql += " ORDER BY start LIMIT ?"
    params.append(min(limit, 200))
    if me and q.strip():
        metrics.bump(conn, me["id"], "search")
    return _with_calendar_links([db.row_to_event(r) for r in conn.execute(sql, params)])


@app.post("/api/auth/signup")
def signup(body: SignupIn, response: Response, conn=Depends(get_conn)):
    try:
        uid = auth.signup(conn, body.email, body.password, body.name, body.interests)
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc))
    _set_session_cookie(response, auth.create_session(conn, uid))
    return _user_or_404(conn, uid)


@app.post("/api/auth/login")
def login(body: LoginIn, response: Response, conn=Depends(get_conn)):
    try:
        uid = auth.login(conn, body.email, body.password)
    except auth.AuthError as exc:
        raise HTTPException(401, str(exc))
    _set_session_cookie(response, auth.create_session(conn, uid))
    return _user_or_404(conn, uid)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, conn=Depends(get_conn)):
    auth.delete_session(conn, request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/auth/me")
def me(me=Depends(current_user), conn=Depends(get_conn)):
    if me is None:
        return None
    metrics.visit(conn, me["id"])  # every page load asks this first, so it doubles as "active today"
    return _user_or_404(conn, me["id"])


@app.post("/api/auth/forgot")
def forgot_password(body: ForgotIn, conn=Depends(get_conn)):
    """Always answers the same way, whether or not the email has an account."""
    if not mailer.configured():
        raise HTTPException(503, "Password reset isn't available: this server can't send email yet")
    try:
        token = auth.request_password_reset(conn, body.email)
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc))
    if token:
        link = f"{config.APP_URL}/?reset={token}"
        mailer.send_email(body.email.strip(), "Reset your CampusRec password", RESET_EMAIL.format(link=link),
                          f"Reset your CampusRec password (link works for one hour):\n{link}\n\n"
                          "If this wasn't you, ignore this email.")
    return {"ok": True, "message": "If that email has an account, a reset link is on its way."}


@app.post("/api/auth/reset")
def reset_password(body: ResetIn, response: Response, conn=Depends(get_conn)):
    try:
        uid = auth.reset_password(conn, body.token, body.new)
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc))
    _set_session_cookie(response, auth.create_session(conn, uid))
    return _user_or_404(conn, uid)


@app.post("/api/auth/password")
def change_password(body: PasswordIn, response: Response, me=Depends(require_user), conn=Depends(get_conn)):
    try:
        auth.change_password(conn, me["id"], body.current, body.new)
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc))
    _set_session_cookie(response, auth.create_session(conn, me["id"]))  # keep this device signed in
    return {"ok": True}


class DeleteIn(BaseModel):
    password: str = Field(max_length=200)


@app.post("/api/auth/delete")
def delete_account(body: DeleteIn, response: Response, me=Depends(require_user), conn=Depends(get_conn)):
    """Deletes the account and everything in it. Asks for the password so a borrowed laptop can't do it."""
    if not auth.verify_password(body.password, me["password_hash"]):
        raise HTTPException(400, "That password isn't right")
    auth.delete_account(conn, me["id"])
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/users/{user_id}")
def get_user(user_id: int, _owner=Depends(require_owner), conn=Depends(get_conn)):
    return _user_or_404(conn, user_id)


@app.patch("/api/users/{user_id}")
def update_user(user_id: int, body: UserPatch, _owner=Depends(require_owner), conn=Depends(get_conn)):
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
def connect_calendar(user_id: int, body: CalendarIn, _owner=Depends(require_owner), conn=Depends(get_conn)):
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


@app.get("/api/google/connect")
def google_connect(me=Depends(require_user), conn=Depends(get_conn)):
    """Start Google Calendar sign-in (the browser navigates here; Google sends it back to the callback)."""
    try:
        return RedirectResponse(google_calendar.authorization_url(conn, me["id"]), status_code=303)
    except google_calendar.GoogleError as exc:
        raise HTTPException(503, str(exc))


@app.get("/api/google/callback")
def google_callback(state: str = "", code: str = "", error: str = "", me=Depends(current_user),
                    conn=Depends(get_conn)):
    def back(result: str, message: str = "") -> RedirectResponse:
        q = urlencode({"google": result, **({"message": message} if message else {})})
        return RedirectResponse(f"/?{q}", status_code=303)

    if error:  # they clicked Cancel, or Google refused
        return back("cancelled" if error == "access_denied" else "error", error)
    if me is None:
        return back("error", "Sign in to CampusRec first, then connect Google Calendar")
    try:
        n = google_calendar.finish(conn, me["id"], state, code)
    except (google_calendar.GoogleError, httpx.HTTPError) as exc:
        return back("error", str(exc))
    return back("connected", str(n))


@app.post("/api/google/sync")
def google_sync(me=Depends(require_user), conn=Depends(get_conn)):
    try:
        return {"busy_blocks": google_calendar.sync(conn, me["id"])}
    except (google_calendar.GoogleError, httpx.HTTPError) as exc:
        raise HTTPException(502, str(exc))


@app.delete("/api/google")
def google_disconnect(me=Depends(require_user), conn=Depends(get_conn)):
    google_calendar.disconnect(conn, me["id"])
    return {"ok": True}


@app.delete("/api/users/{user_id}/calendar")
def disconnect_calendar(user_id: int, _owner=Depends(require_owner), conn=Depends(get_conn)):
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
                    topics: list[str] = Query(default=[]),
                    when: Literal["today", "tomorrow", "weekend"] | None = None, free: bool = False,
                    _owner=Depends(require_owner), conn=Depends(get_conn)):
    recs = recommender.recommend(conn, user_id, days=max(1, min(days, config.HORIZON_DAYS)),
                                 limit=max(1, min(limit, 100)), include_private=include_private,
                                 topics=[t for t in topics if t in TOPICS] or None,
                                 when=when, free_only=free)
    metrics.bump(conn, user_id, "recs_served", len(recs))
    return _with_calendar_links(recs)


@app.get("/api/users/{user_id}/plans")
def plans(user_id: int, _owner=Depends(require_owner), conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    return _with_calendar_links(recommender.plans(conn, user_id))


@app.get("/api/users/{user_id}/saved")
def saved(user_id: int, _owner=Depends(require_owner), conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    return _with_calendar_links(recommender.saved(conn, user_id))


@app.get("/api/users/{user_id}/busy")
def busy(user_id: int, days: int = 7, _owner=Depends(require_owner), conn=Depends(get_conn)):
    """Busy times from their connected calendars, for the week view. Google ones carry no titles."""
    now = db.utcnow()
    rows = conn.execute(
        "SELECT start, end, summary, source FROM busy WHERE user_id = ? AND end > ? AND start < ? ORDER BY start",
        (user_id, db.iso(now - timedelta(days=1)), db.iso(now + timedelta(days=max(1, min(days, 31))))))
    return [dict(r) for r in rows]


@app.get("/api/users/{user_id}/digest", response_class=HTMLResponse)
def digest_preview(user_id: int, _owner=Depends(require_owner), conn=Depends(get_conn)):
    """The weekly email as it would be sent right now."""
    _user_or_404(conn, user_id)
    return digest.build(conn, user_id)["html"]


@app.get("/api/users/{user_id}/plans.ics")
def plans_ics(user_id: int, key: str = "", me=Depends(current_user), conn=Depends(get_conn)):
    """Everything they're going to, as one calendar file. Calendar apps fetch this without cookies,
    so the per-user inbox token doubles as the secret in the URL."""
    user = _user_or_404(conn, user_id)
    signed_in = me is not None and me["id"] == user_id
    if not signed_in and not (key and hmac.compare_digest(key, user["inbox_token"] or "")):
        raise HTTPException(403, "Bad key")
    body = export.event_to_ics(recommender.plans(conn, user_id), calendar_name=f"CampusRec: {user['name']}")
    return Response(body, media_type="text/calendar")


@app.post("/api/users/{user_id}/feedback")
def add_feedback(user_id: int, body: FeedbackIn, _owner=Depends(require_owner), conn=Depends(get_conn)):
    _user_or_404(conn, user_id)
    if conn.execute("SELECT 1 FROM events WHERE id = ?", (body.event_id,)).fetchone() is None:
        raise HTTPException(404, "Event not found")
    with conn:
        conn.execute("INSERT OR REPLACE INTO feedback VALUES (?, ?, ?, ?)",
                     (user_id, body.event_id, body.kind, db.iso(db.utcnow())))
    return {"ok": True}


@app.post("/api/users/{user_id}/emails")
def add_email(user_id: int, body: EmailIn, _owner=Depends(require_owner), conn=Depends(get_conn)):
    """Paste an announcement (full email source or just the text); its events go to this student."""
    _user_or_404(conn, user_id)
    return emails.process(conn, emails.message_from_text(body.raw), user_id=user_id)


@app.get("/api/users/{user_id}/emails")
def list_emails(user_id: int, _owner=Depends(require_owner), conn=Depends(get_conn)):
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
def remove_feedback(user_id: int, event_id: str, _owner=Depends(require_owner), conn=Depends(get_conn)):
    with conn:
        conn.execute("DELETE FROM feedback WHERE user_id = ? AND event_id = ?", (user_id, event_id))
    return {"ok": True}
