import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from campusrec import api, calendar_sync, config, db, google_calendar


class FakeGoogle:
    """Stands in for Google's token, freeBusy and revoke endpoints."""

    def __init__(self, scope=google_calendar.SCOPE, refresh_ok=True):
        self.scope, self.refresh_ok = scope, refresh_ok
        self.calls: list[tuple[str, dict]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == google_calendar.TOKEN_URL:
            form = parse_qs(request.content.decode())
            self.calls.append(("token", form))
            if form["grant_type"] == ["authorization_code"]:
                return httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-1",
                                                 "expires_in": 3600, "scope": self.scope})
            if not self.refresh_ok:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "at-2", "expires_in": 3600, "scope": self.scope})
        if url == google_calendar.FREEBUSY_URL:
            body = json.loads(request.content)
            self.calls.append(("freebusy", {"auth": request.headers["authorization"], **body}))
            return httpx.Response(200, json={"calendars": {"primary": {"busy": [
                {"start": "2026-12-02T15:00:00Z", "end": "2026-12-02T16:15:00Z"},
                {"start": "2026-12-03T19:00:00-05:00", "end": "2026-12-03T20:00:00-05:00"},
            ]}}})
        if url.startswith(google_calendar.REVOKE_URL):
            self.calls.append(("revoke", parse_qs(request.content.decode())))
            return httpx.Response(200)
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(config, "GOOGLE_CLIENT_SECRET", "secret")
    c = db.connect(tmp_path / "t.db")
    google_calendar.ensure_schema(c)
    c.execute("INSERT INTO users (id, name, inbox_token) VALUES (1, 'A', 't1'), (2, 'B', 't2')")
    c.commit()
    return c


def state_from(url: str) -> str:
    q = parse_qs(urlparse(url).query)
    assert q["scope"] == [google_calendar.SCOPE] and q["access_type"] == ["offline"]
    return q["state"][0]


def test_connect_imports_busy_times_without_titles(conn):
    g = FakeGoogle()
    n = google_calendar.finish(conn, 1, state_from(google_calendar.authorization_url(conn, 1)), "code", client=g.client())
    assert n == 2
    rows = conn.execute("SELECT start, end, summary, source FROM busy WHERE user_id = 1 ORDER BY start").fetchall()
    assert [tuple(r) for r in rows] == [
        ("2026-12-02T15:00:00+00:00", "2026-12-02T16:15:00+00:00", "your Google Calendar", "google"),
        ("2026-12-04T00:00:00+00:00", "2026-12-04T01:00:00+00:00", "your Google Calendar", "google"),
    ]
    assert google_calendar.status(conn, 1)["busy_blocks"] == 2


def test_state_is_single_use_and_bound_to_the_user(conn):
    g = FakeGoogle()
    state = state_from(google_calendar.authorization_url(conn, 1))
    with pytest.raises(google_calendar.GoogleError):  # someone else can't finish user 1's sign-in
        google_calendar.finish(conn, 2, state, "code", client=g.client())
    with pytest.raises(google_calendar.GoogleError):  # and it's gone now
        google_calendar.finish(conn, 1, state, "code", client=g.client())


def test_unticked_calendar_permission_is_rejected(conn):
    g = FakeGoogle(scope="openid")
    with pytest.raises(google_calendar.GoogleError, match="wasn't granted"):
        google_calendar.finish(conn, 1, state_from(google_calendar.authorization_url(conn, 1)), "c", client=g.client())
    assert google_calendar.status(conn, 1) is None


def test_expired_access_token_is_refreshed(conn):
    g = FakeGoogle()
    google_calendar.finish(conn, 1, state_from(google_calendar.authorization_url(conn, 1)), "c", client=g.client())
    conn.execute("UPDATE google_accounts SET access_expires = '2000-01-01T00:00:00+00:00'")
    conn.commit()
    google_calendar.sync(conn, 1, client=g.client())
    assert g.calls[-1][1]["auth"] == "Bearer at-2"


def test_revoked_access_disconnects(conn):
    g = FakeGoogle()
    google_calendar.finish(conn, 1, state_from(google_calendar.authorization_url(conn, 1)), "c", client=g.client())
    conn.execute("UPDATE google_accounts SET access_expires = '2000-01-01T00:00:00+00:00'")
    conn.commit()
    g.refresh_ok = False
    with pytest.raises(google_calendar.GoogleError, match="revoked"):
        google_calendar.sync(conn, 1, client=g.client())
    assert google_calendar.status(conn, 1) is None
    assert conn.execute("SELECT COUNT(*) FROM busy WHERE user_id = 1").fetchone()[0] == 0


def test_google_and_ical_busy_times_are_kept_separately(conn):
    calendar_sync.save_busy(conn, 1, [{"start": "2026-12-01T14:00:00+00:00", "end": "2026-12-01T15:00:00+00:00",
                                       "summary": "CS 3110"}])
    g = FakeGoogle()
    google_calendar.finish(conn, 1, state_from(google_calendar.authorization_url(conn, 1)), "c", client=g.client())
    google_calendar.disconnect(conn, 1, client=g.client())
    assert [r[0] for r in conn.execute("SELECT summary FROM busy WHERE user_id = 1")] == ["CS 3110"]
    assert g.calls[-1] == ("revoke", {"token": ["rt-1"]})


def test_oauth_round_trip_through_the_api(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(config, "SCHEDULER_ENABLED", False)
    monkeypatch.setattr(config, "GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setattr(config, "GOOGLE_CLIENT_SECRET", "secret")
    g = FakeGoogle()
    monkeypatch.setattr(google_calendar, "_client", lambda client=None: client or g.client())
    with TestClient(api.app) as client:
        assert client.get("/api/google/connect", follow_redirects=False).status_code == 401
        uid = client.post("/api/auth/signup", json={"email": "a@cornell.edu", "password": "longenough"}).json()["id"]
        r = client.get("/api/google/connect", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith(google_calendar.AUTH_URL)
        state = state_from(r.headers["location"])

        r = client.get("/api/google/callback", params={"state": state, "code": "abc"}, follow_redirects=False)
        assert r.headers["location"] == "/?google=connected&message=2"
        me = client.get(f"/api/users/{uid}").json()
        assert me["google"]["busy_blocks"] == 2 and me["busy_blocks"] == 0

        r = client.get("/api/google/callback", params={"error": "access_denied"}, follow_redirects=False)
        assert r.headers["location"] == "/?google=cancelled&message=access_denied"
        assert client.delete("/api/google").status_code == 200
        assert client.get(f"/api/users/{uid}").json()["google"] is None


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/x.ics", "http://localhost/x.ics", "http://169.254.169.254/latest/meta-data",
    "http://10.0.0.5/cal.ics", "http://[::1]/cal.ics", "file:///etc/passwd",
])
def test_calendar_link_fetch_refuses_private_addresses(url):
    with pytest.raises(calendar_sync.CalendarError):
        calendar_sync.fetch_ics(url)


def test_calendar_link_redirect_to_private_address_is_refused(monkeypatch):
    def fake_resolve(host):
        return {"public.example": ["93.184.216.34"], "internal": ["10.1.2.3"]}[host]
    monkeypatch.setattr(calendar_sync, "_resolve", fake_resolve)

    def handler(request):
        return httpx.Response(302, headers={"location": "http://internal/secret.ics"})
    real_client = httpx.Client
    monkeypatch.setattr(calendar_sync.httpx, "Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    with pytest.raises(calendar_sync.CalendarError, match="private"):
        calendar_sync.fetch_ics("https://public.example/cal.ics")
