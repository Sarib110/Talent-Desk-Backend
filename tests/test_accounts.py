import asyncio
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from main import app
from talentdesk.adapters.inbound.http import auth
from talentdesk.application import accounts
from talentdesk.application.local_hiring import team
from talentdesk.domain import accounts as rules

ADMIN, MATE, OUTSIDER = "admin@x.com", "mate@x.com", "outsider@x.com"
GOOD, BETTER = "violet tram copper", "harbour lamp eleven"


class FakeAccountStore:
    def __init__(self):
        self.accounts, self.sessions, self.links, self.tries = {}, {}, {}, {}

    async def take_attempt(self, email, limit, window):
        self.tries[email] = self.tries.get(email, 0) + 1
        return self.tries[email] <= limit

    async def clear_attempts(self, email):
        self.tries.pop(email, None)

    async def account(self, email):
        return self.accounts.get(email)

    async def open_session(self, token_hash, email, lasts):
        self.sessions[token_hash] = (email, lasts)

    async def session_account(self, token_hash):
        email, _ = self.sessions.get(token_hash, (None, None))
        return self.accounts.get(email)

    async def close_session(self, token_hash):
        self.sessions.pop(token_hash, None)

    async def save_link(self, token_hash, email, by, lasts):
        self.links = {k: v for k, v in self.links.items() if v != email} | {token_hash: email}

    async def link(self, token_hash):
        email = self.links.get(token_hash)
        return email and {"email": email, "name": "", "has_password": email in self.accounts}

    async def use_link(self, token_hash, name, password_hash):
        email = self.links.pop(token_hash, None)
        if email:
            self.accounts[email] = {"email": email, "name": name, "password_hash": password_hash}
            self.sessions = {k: v for k, v in self.sessions.items() if v[0] != email}
        return bool(email)

    async def change_password(self, email, password_hash, keep_session):
        self.accounts[email]["password_hash"] = password_hash
        self.sessions = {k: v for k, v in self.sessions.items() if v[0] != email or k == keep_session}


class FakeTeamStore:
    async def member_access(self, email, login_name, read_named, built_in):
        return ({"email": email, "name": ""} if email == MATE else None), [], []


@pytest.fixture(autouse=True)
def store(monkeypatch):
    fake = FakeAccountStore()
    monkeypatch.setenv("TEAM_ACCESS", "true")
    monkeypatch.setenv("TEAM_ADMINS", ADMIN)
    monkeypatch.setattr(accounts, "account_store", fake)
    monkeypatch.setattr(accounts, "team_store", FakeTeamStore())
    monkeypatch.setattr(team, "team_store", FakeTeamStore())
    monkeypatch.setattr(rules, "_LOG_N", 8)
    accounts._nobody.cache_clear()
    return fake


def browser():
    return TestClient(app, raise_server_exceptions=False)


def post(client, path, **body):
    return client.post(f"/api/auth/{path}", json=body)


def entered(email=ADMIN, password=GOOD):
    client = browser()
    link = client.link_used = _link(email)
    assert post(client, "set-password", token=link, name="Test Person", password=password).status_code == 200
    return client


def _link(email):
    return asyncio.run(accounts.create_link(email, ADMIN))[0]


def who(client):
    return client.get("/api/auth/session").json()["user"]


def test_nobody_is_signed_in_at_first():
    client = browser()
    assert client.get("/api/auth/session").json() == {"user": None, "account": False}
    assert client.post("/api/team/members", json={}).status_code == 401


def test_a_link_sets_the_password_once_and_signs_in():
    client = entered()
    assert who(client) == {"email": ADMIN, "name": "Test Person"}
    assert client.get("/api/auth/session").json()["account"] is True
    again = post(browser(), "set-password", token=client.link_used, name="X", password=GOOD)
    assert again.status_code == 404 and again.json()["detail"] == accounts.LINK_GONE


def test_a_newer_link_replaces_the_older_one():
    first, second = _link(MATE), _link(MATE)
    assert post(browser(), "link", token=first).status_code == 404
    assert post(browser(), "link", token=second).json() == {"email": MATE, "name": "", "reset": False}


def test_sign_in_and_out(store):
    entered()
    client = browser()
    reply = post(client, "sign-in", email=" Admin@X.com ", password=GOOD, remember=True)
    assert reply.status_code == 200
    cookie = reply.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=1209600" in cookie
    assert who(client)["email"] == ADMIN
    kept = client.cookies[auth.SESSION_COOKIE]
    assert kept not in store.sessions
    post(client, "sign-out")
    assert who(client) is None
    stolen = browser()
    stolen.cookies.set(auth.SESSION_COOKIE, kept)
    assert who(stolen) is None


def test_the_cookie_is_secure_away_from_localhost():
    entered()
    client = TestClient(app, base_url="http://talent.example.com")
    assert "secure" in post(client, "sign-in", email=ADMIN, password=GOOD).headers["set-cookie"].lower()


def test_wrong_password_and_unknown_person_look_the_same():
    entered()
    replies = [post(browser(), "sign-in", email=e, password="not this one") for e in (ADMIN, OUTSIDER)]
    assert [r.status_code for r in replies] == [401, 401]
    assert replies[0].json() == replies[1].json()


def test_too_many_tries_lock_even_the_right_password():
    entered()
    for _ in range(accounts.ATTEMPTS):
        assert post(browser(), "sign-in", email=ADMIN, password="wrong").status_code == 401
    assert post(browser(), "sign-in", email=ADMIN, password=GOOD).status_code == 429


def test_changing_the_password_signs_out_the_other_browsers():
    here, there = entered(), browser()
    post(there, "sign-in", email=ADMIN, password=GOOD)
    assert post(here, "change-password", current="wrong", password=BETTER).status_code == 403
    assert post(here, "change-password", current=GOOD, password="short").json()["detail"] == rules.TOO_SHORT
    assert post(here, "change-password", current=GOOD, password=BETTER).status_code == 200
    assert who(here) and who(there) is None
    assert post(browser(), "sign-in", email=ADMIN, password=GOOD).status_code == 401
    assert post(browser(), "sign-in", email=ADMIN, password=BETTER).status_code == 200


def test_only_admins_make_links_and_only_for_the_team():
    admin, mate = entered(), entered(MATE)
    path = "/api/team/members/{}/sign-in-link"
    assert mate.post(path.format(ADMIN)).status_code == 403
    assert admin.post(path.format(OUTSIDER)).status_code == 400
    made = admin.post(path.format(MATE)).json()
    assert made["reset"] is True and post(browser(), "link", token=made["token"]).status_code == 200


def test_a_portal_token_still_works_but_not_without_a_key(monkeypatch):
    import jwt

    token = jwt.encode({"user_id": "u", "workspace_id": "w", "email": MATE}, auth.SECRET_KEY, algorithm="HS256")
    headers = {"Authorization": f"Bearer {token}"}
    assert browser().get("/api/auth/session", headers=headers).json()["user"]["email"] == MATE
    monkeypatch.setattr(auth, "SECRET_KEY", "")
    assert browser().get("/api/auth/session", headers=headers).json()["user"] is None


@pytest.mark.parametrize(
    "password, problem",
    [
        ("short", rules.TOO_SHORT),
        ("x" * 201, rules.TOO_LONG),
        ("aaaaaaaaaaaa", rules.TOO_SIMPLE),
        ("Password123456", rules.TOO_SIMPLE),
        ("password12345", rules.TOO_SIMPLE),
        ("Welcome2027!", rules.TOO_SIMPLE),
        ("sara.ali-2027!", rules.HOLDS_NAME),
        (GOOD, None),
    ],
)
def test_password_rules(password, problem):
    assert rules.password_problem(password, "sara.ali@x.com") == problem


def test_stored_passwords_are_salted_and_checked():
    one, two = rules.hash_password(GOOD), rules.hash_password(GOOD)
    assert one != two and GOOD not in one
    assert rules.verify_password(GOOD, one) and not rules.verify_password(BETTER, one)
    assert not rules.verify_password(GOOD, "rubbish")


def test_sessions_end():
    assert accounts.SESSION <= timedelta(hours=24) and accounts.LONG_SESSION <= timedelta(days=30)


@pytest.mark.parametrize(
    "env, seed, made", [("development", "true", True), ("development", "false", False), ("production", "true", False)]
)
def test_the_demo_admin_is_only_for_local_work(monkeypatch, store, env, seed, made):
    settings = {"ENV": env, "SEED_DEMO": seed, "DEMO_ADMIN_EMAIL": ADMIN, "DEMO_ADMIN_PASSWORD": GOOD}
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    asyncio.run(accounts.seed_demo_admin())
    assert (ADMIN in store.accounts) is made


def test_the_demo_admin_keeps_a_changed_password(monkeypatch, store):
    entered()
    for name, value in {"ENV": "development", "SEED_DEMO": "true", "DEMO_ADMIN_EMAIL": ADMIN}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DEMO_ADMIN_PASSWORD", BETTER)
    asyncio.run(accounts.seed_demo_admin())
    assert post(browser(), "sign-in", email=ADMIN, password=GOOD).status_code == 200
