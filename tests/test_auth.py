import pytest
from fastapi.testclient import TestClient

from campusrec import api, auth, config, db


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "SCHEDULER_ENABLED", False)
    with TestClient(api.app) as c:
        yield c


def signup(client, email="ada@cornell.edu", password="correct horse", name="Ada"):
    return client.post("/api/auth/signup", json={"email": email, "password": password, "name": name,
                                                 "interests": "AI, hiking"})


def test_password_hashing_round_trip():
    h = auth.hash_password("s3cret-pass")
    assert h.startswith("scrypt$") and auth.verify_password("s3cret-pass", h)
    assert not auth.verify_password("wrong", h) and not auth.verify_password("x", None)


def test_signup_sets_cookie_and_me_works(client):
    r = signup(client)
    assert r.status_code == 200, r.text
    assert api.SESSION_COOKIE in r.cookies
    body = r.json()
    assert body["email"] == "ada@cornell.edu" and "password_hash" not in body
    assert client.get("/api/auth/me").json()["name"] == "Ada"


def test_signup_validation(client):
    assert signup(client, password="short").status_code == 400
    assert signup(client, email="nope").status_code == 400
    signup(client)
    assert "already exists" in signup(client).json()["detail"]


def test_login_logout(client):
    uid = signup(client).json()["id"]
    client.post("/api/auth/logout")
    assert client.get("/api/auth/me").json() is None
    assert client.get(f"/api/users/{uid}").status_code == 401

    assert client.post("/api/auth/login", json={"email": "ADA@cornell.edu", "password": "wrong"}).status_code == 401
    r = client.post("/api/auth/login", json={"email": "ADA@cornell.edu", "password": "correct horse"})
    assert r.status_code == 200 and client.get(f"/api/users/{uid}").status_code == 200


def test_users_cannot_touch_each_other(client):
    ada = signup(client).json()["id"]
    client.post("/api/auth/logout")
    bob = signup(client, email="bob@cornell.edu", name="Bob").json()["id"]
    assert client.get(f"/api/users/{bob}/recommendations").status_code == 200
    assert client.get(f"/api/users/{ada}").status_code == 403
    assert client.get(f"/api/users/{ada}/recommendations").status_code == 403
    assert client.patch(f"/api/users/{ada}", json={"name": "Hacked"}).status_code == 403
    assert client.post(f"/api/users/{ada}/feedback", json={"event_id": "x", "kind": "going"}).status_code == 403


def test_plans_feed_needs_key_without_cookie(client):
    me = signup(client).json()
    client.post("/api/auth/logout")
    assert client.get(f"/api/users/{me['id']}/plans.ics").status_code == 403
    r = client.get(f"/api/users/{me['id']}/plans.ics", params={"key": me["inbox_token"]})
    assert r.status_code == 200 and "BEGIN:VCALENDAR" in r.text


def test_change_password_invalidates_other_sessions(client):
    uid = signup(client).json()["id"]
    other = TestClient(api.app)
    other.post("/api/auth/login", json={"email": "ada@cornell.edu", "password": "correct horse"})
    assert other.get(f"/api/users/{uid}").status_code == 200

    r = client.post("/api/auth/password", json={"current": "correct horse", "new": "battery staple"})
    assert r.status_code == 200
    assert client.get(f"/api/users/{uid}").status_code == 200   # this device stays signed in
    assert other.get(f"/api/users/{uid}").status_code == 401    # the other one is out


def test_password_reset_flow(client, tmp_path, monkeypatch):
    outbox = tmp_path / "outbox"
    monkeypatch.setenv("CAMPUSREC_MAIL_OUTBOX", str(outbox))
    uid = signup(client).json()["id"]
    client.post("/api/auth/logout")

    # Unknown email: same answer, no mail.
    r = client.post("/api/auth/forgot", json={"email": "nobody@cornell.edu"})
    assert r.status_code == 200 and not outbox.exists()

    r = client.post("/api/auth/forgot", json={"email": "Ada@cornell.edu"})
    assert r.status_code == 200
    [eml] = list(outbox.iterdir())
    import re
    token = re.search(r"\?reset=([\w-]+)", eml.read_text(encoding="utf-8", errors="ignore")).group(1)

    assert client.post("/api/auth/reset", json={"token": token, "new": "short"}).status_code == 400
    assert client.post("/api/auth/reset", json={"token": "bogus", "new": "battery staple"}).status_code == 400
    r = client.post("/api/auth/reset", json={"token": token, "new": "battery staple"})
    assert r.status_code == 200 and client.get(f"/api/users/{uid}").status_code == 200  # signed in
    # single use
    assert client.post("/api/auth/reset", json={"token": token, "new": "another one!"}).status_code == 400
    # old password gone, new one works
    client.post("/api/auth/logout")
    assert client.post("/api/auth/login", json={"email": "ada@cornell.edu", "password": "correct horse"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "ada@cornell.edu", "password": "battery staple"}).status_code == 200


def test_forgot_unavailable_without_mail(client, monkeypatch):
    monkeypatch.delenv("CAMPUSREC_MAIL_OUTBOX", raising=False)
    monkeypatch.setattr(config, "SMTP_HOST", "")
    assert client.post("/api/auth/forgot", json={"email": "ada@cornell.edu"}).status_code == 503


def test_login_rate_limited(client):
    signup(client)
    for _ in range(auth.LOGIN_ATTEMPTS):
        client.post("/api/auth/login", json={"email": "ada@cornell.edu", "password": "wrong"})
    r = client.post("/api/auth/login", json={"email": "ada@cornell.edu", "password": "correct horse"})
    assert r.status_code == 401 and "Too many" in r.json()["detail"]
