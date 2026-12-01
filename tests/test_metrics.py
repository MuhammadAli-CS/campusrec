from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from campusrec import api, config, db, digest, emails, metrics

NOW = datetime(2026, 11, 2, 15, tzinfo=timezone.utc)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "SCHEDULER_ENABLED", False)
    monkeypatch.setattr(config, "ADMIN_EMAILS", {"admin@cornell.edu"})
    with TestClient(api.app) as c:
        yield c


def signup(client, email):
    return client.post("/api/auth/signup", json={"email": email, "password": "long enough pw", "name": "A"}).json()


def test_visits_recommendations_and_admin_report(client):
    uid = signup(client, "admin@cornell.edu")["id"]
    client.get("/api/auth/me")
    client.get("/api/auth/me")   # same day counts once
    client.get(f"/api/users/{uid}/recommendations")
    client.get("/api/events", params={"q": "jazz"})
    r = client.get("/api/admin/stats").json()
    assert r["users"]["total"] == 1 and r["users"]["active_7d"] == 1
    assert r["engagement"]["searches_total"] == 1
    assert "Users            1 total" in metrics.format_report(r)

    client.post("/api/auth/logout")
    signup(client, "student@cornell.edu")
    assert client.get("/api/admin/stats").status_code == 403


def test_returning_users_need_two_distinct_days(tmp_path):
    conn = db.connect(tmp_path / "m.db")
    metrics.ensure_schema(conn)
    conn.execute("INSERT INTO users (id, name, inbox_token, password_hash) VALUES (1, 'A', 't', 'x')")
    conn.commit()
    metrics.visit(conn, 1, now=NOW)
    assert metrics.report(conn, now=NOW)["users"]["returning_30d"] == 0
    metrics.visit(conn, 1, now=NOW + timedelta(days=2))
    assert metrics.report(conn, now=NOW + timedelta(days=2))["users"]["returning_30d"] == 1


def test_digest_open_and_signed_click_tracking(tmp_path, monkeypatch, client):
    monkeypatch.setenv("CAMPUSREC_MAIL_OUTBOX", str(tmp_path / "outbox"))
    uid = signup(client, "admin@cornell.edu")["id"]
    conn = db.connect(config.DB_PATH)
    conn.execute("UPDATE users SET digest_enabled = 1 WHERE id = ?", (uid,))
    conn.commit()
    digest.send(conn, uid)
    [eml] = list((tmp_path / "outbox").iterdir())
    html = eml.read_text(encoding="utf-8", errors="ignore").replace("=\n", "").replace("=3D", "=")
    token = conn.execute("SELECT token FROM digests").fetchone()[0]
    assert f"/d/{token}/o.gif" in html and f"/d/{token}/c?" in html

    assert client.get(f"/d/{token}/o.gif").headers["content-type"] == "image/gif"
    link = metrics.tracked_link(conn, token, "https://events.cornell.edu/event/x")
    q = parse_qs(urlparse(link).query)
    r = client.get(f"/d/{token}/c", params={"u": q["u"][0], "s": q["s"][0]}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://events.cornell.edu/event/x"

    # someone editing the target can't turn this into an open redirect
    r = client.get(f"/d/{token}/c", params={"u": "https://evil.example", "s": q["s"][0]}, follow_redirects=False)
    assert r.headers["location"] == "/"

    m = client.get("/api/admin/stats").json()["sunday_email"]
    assert m == {"sent": 1, "opened": 1, "clicked": 1, "open_rate": 1.0, "click_rate": 1.0}


def test_preview_has_no_tracking(client):
    uid = signup(client, "a@cornell.edu")["id"]
    html = client.get(f"/api/users/{uid}/digest").text
    assert "/d/" not in html


def test_delete_account_removes_private_email_events(client, tmp_path):
    a = signup(client, "a@cornell.edu")
    raw = ("Subject: [AI Club] Workshop\n\nJoin us Thursday, December 31 from 6:30-8pm. Where: Gates Hall G01.")
    client.post(f"/api/users/{a['id']}/emails", json={"raw": raw})
    conn = db.connect(config.DB_PATH)
    assert conn.execute("SELECT COUNT(*) FROM events WHERE source = 'email'").fetchone()[0] == 1

    assert client.post("/api/auth/delete", json={"password": "wrong"}).status_code == 400
    assert client.post("/api/auth/delete", json={"password": "long enough pw"}).status_code == 200
    assert client.get("/api/auth/me").json() is None
    # the event came from a's own email; it must not become public now that a is gone
    assert conn.execute("SELECT COUNT(*) FROM events WHERE source = 'email'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM email_messages").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def test_privacy_page(client):
    r = client.get("/privacy")
    assert r.status_code == 200 and "free/busy" in r.text
