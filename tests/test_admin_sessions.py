import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.api.routes import auth
from app.main import app
from app.models.tables import LoginLog

ADMIN = "https://timecode-admin.bssm.dev"
WEB = "https://timecode.bssm.dev"
logins: list[tuple[str, bool]] = []  # record_login 대신 모아 둔 기록
IDENTITY = {"email": "teacher@bssm.hs.kr", "subject": "google-id", "hd": "bssm.hs.kr"}


@pytest.fixture
def login_services(monkeypatch):
    settings = auth.get_settings()
    monkeypatch.setattr(settings, "jwt_secret", "test-signing-key-with-enough-characters")
    monkeypatch.setattr(settings, "google_client_id", "client")
    monkeypatch.setattr(settings, "google_client_secret", "secret")
    monkeypatch.setattr(settings, "google_redirect_uri", f"{WEB}/api/auth/google/callback")
    monkeypatch.setattr(
        settings, "admin_google_redirect_uri", f"{ADMIN}/api/admin/auth/google/callback"
    )
    monkeypatch.setattr(settings, "admin_origin", ADMIN)
    monkeypatch.setattr(settings, "web_origin", WEB)
    monkeypatch.setattr(settings, "env", "prod")

    records = {}
    logins.clear()

    def delete(*keys):
        for key in keys:
            records.pop(key, None)

    def rotate(script, count, old, new, value, seconds, expected_hash):
        if old not in records:
            return 0
        fingerprint = json.loads(records[old]).get("refresh_hash")
        if old == new and fingerprint and fingerprint != expected_hash:
            return 0
        del records[old]
        records[new] = value
        return 1

    monkeypatch.setattr(auth.redis_client, "get", records.get)
    monkeypatch.setattr(auth.redis_client, "getdel", lambda key: records.pop(key, None))
    monkeypatch.setattr(
        auth.redis_client, "set", lambda key, value, ex: records.update({key: value})
    )
    monkeypatch.setattr(auth.redis_client, "eval", rotate)
    monkeypatch.setattr(auth.redis_client, "delete", delete)
    monkeypatch.setattr(auth, "exchange_google_code", lambda code, redirect_uri: "id-token")
    monkeypatch.setattr(auth, "google_identity", lambda token, nonce: IDENTITY)
    account = {
        "id": 1,
        "name": "교사",
        "email": IDENTITY["email"],
        "roles": ["teacher", "admin"],
        "consent_required": True,
    }

    def load_account(identity, *, accept_consent=False, sync_profile=False):
        assert identity["subject"] == IDENTITY["subject"]
        if accept_consent:
            account["consent_required"] = False
        return account.copy()

    monkeypatch.setattr(auth, "load_account", load_account)
    monkeypatch.setattr(
        auth,
        "record_login",
        lambda request, audience, *, success, user_id=None: logins.append((audience, success)),
    )
    return records, account


def google_callback(client, origin, prefix):
    start = client.get(f"{origin}{prefix}/google", follow_redirects=False)
    assert start.status_code == 302
    query = parse_qs(urlsplit(start.headers["Location"]).query)
    assert query["redirect_uri"] == [f"{origin}{prefix}/google/callback"]
    return client.get(
        f"{origin}{prefix}/google/callback",
        params={"code": "test-code", "state": query["state"][0]},
        follow_redirects=False,
    )


def redirected(response, url):
    assert response.status_code == 302
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Location"] == url
    return True


def test_consent_and_separate_admin_session(login_services):
    records, account = login_services
    with TestClient(app) as client:
        callback = google_callback(client, WEB, "/api/auth")
        assert redirected(callback, f"{WEB}/teacher/login?consent=1")
        assert logins == []
        assert client.get(f"{WEB}/api/auth/me").status_code == 401
        state = client.get(f"{WEB}/api/auth/consent")
        assert state.json() == {"consent_required": True}
        assert state.headers["Cache-Control"] == "no-store"
        assert client.post(f"{WEB}/api/auth/consent", json={"accepted": False}).status_code == 400
        assert account["consent_required"] is True
        assert client.post(f"{WEB}/api/auth/consent", json={"accepted": True}).status_code == 200
        assert client.get(f"{WEB}/api/auth/consent").status_code == 401

        assert client.delete(f"{ADMIN}/api/base-slots/1").status_code == 401
        admin_login = google_callback(client, ADMIN, "/api/admin/auth")
        assert redirected(admin_login, f"{ADMIN}/")
        assert logins == [("app", True), ("admin", True)]
        cookies = [
            cookie
            for cookie in admin_login.headers.get_list("set-cookie")
            if cookie.startswith("admin_timecode_access=")
        ]
        assert len(cookies) == 1
        assert (
            "Secure" in cookies[0] and "HttpOnly" in cookies[0] and "SameSite=strict" in cookies[0]
        )
        assert "Domain=" not in cookies[0]
        assert {json.loads(record)["aud"] for record in records.values()} == {"app", "admin"}

        assert client.get(f"{ADMIN}/api/admin/auth/me").status_code == 200
        assert client.get(f"{WEB}/api/admin/auth/me").status_code == 403
        assert (
            client.post(f"{ADMIN}/api/admin/auth/refresh", headers={"Origin": WEB}).status_code
            == 403
        )
        assert (
            client.post(f"{ADMIN}/api/admin/auth/refresh", headers={"Origin": ADMIN}).status_code
            == 200
        )

        assert client.post(f"{ADMIN}/api/admin/auth/logout").status_code == 200
        assert client.get(f"{ADMIN}/api/admin/auth/me").status_code == 401
        assert client.get(f"{WEB}/api/auth/me").status_code == 200


def test_teacher_cannot_open_admin_session(login_services):
    records, account = login_services
    account["roles"] = ["teacher"]
    with TestClient(app) as client:
        response = google_callback(client, ADMIN, "/api/admin/auth")
        assert redirected(response, f"{ADMIN}/login?error=forbidden")
        assert logins == [("admin", False)]
        assert records == {}


def test_admin_consent_issues_admin_session(login_services):
    records, account = login_services
    with TestClient(app) as client:
        callback = google_callback(client, ADMIN, "/api/admin/auth")
        assert redirected(callback, f"{ADMIN}/login?consent=1")
        assert client.get(f"{ADMIN}/api/admin/auth/me").status_code == 401
        assert client.get(f"{ADMIN}/api/admin/auth/consent").json() == {"consent_required": True}
        response = client.post(f"{ADMIN}/api/admin/auth/consent", json={"accepted": True})
        assert response.status_code == 200
        assert account["consent_required"] is False
        assert client.get(f"{ADMIN}/api/admin/auth/me").status_code == 200
        assert client.get(f"{WEB}/api/auth/me").status_code == 401
        assert {json.loads(record)["aud"] for record in records.values()} == {"admin"}


def test_logout_cancels_pending_admin_login(login_services):
    records, _ = login_services
    with TestClient(app) as client:
        client.get(f"{ADMIN}/api/admin/auth/google", follow_redirects=False)
        assert any(key.startswith("auth:admin:oauth:") for key in records)
        assert client.post(f"{ADMIN}/api/admin/auth/logout").status_code == 200
        assert records == {}
        assert not any(cookie.name == "admin_google_oauth_state" for cookie in client.cookies.jar)


def test_admin_account_switch_retires_previous_session(login_services):
    records, account = login_services
    account["consent_required"] = False
    with TestClient(app) as client:
        assert redirected(google_callback(client, ADMIN, "/api/admin/auth"), f"{ADMIN}/")
        start = client.get(f"{ADMIN}/api/admin/auth/google", follow_redirects=False)
        state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]

        before = client.cookies.get("admin_timecode_refresh")
        assert client.post(f"{ADMIN}/api/admin/auth/refresh").status_code == 200
        assert client.cookies.get("admin_timecode_refresh") != before
        assert client.post(f"{ADMIN}/api/admin/auth/refresh").status_code == 200
        # On Google's return only the Lax state cookie accompanies the navigation.
        for cookie in list(client.cookies.jar):
            if cookie.name in ("admin_timecode_access", "admin_timecode_refresh"):
                client.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)
        account["roles"] = ["teacher"]
        result = client.get(
            f"{ADMIN}/api/admin/auth/google/callback",
            params={"code": "test-code", "state": state},
            follow_redirects=False,
        )
        assert redirected(result, f"{ADMIN}/login?error=forbidden")
        assert records == {}


@pytest.mark.parametrize(
    "value",
    [
        "broken",
        "{}",
        '{"aud":"admin","previous_keys":[]}',
        json.dumps({"aud": "app", "previous_keys": [auth.session_key("refresh", "test", "admin")]}),
        json.dumps({"aud": "app", "previous_keys": ["unrelated"]}),
    ],
)
def test_unusable_oauth_state(login_services, value):
    records, _ = login_services
    with TestClient(app, base_url=WEB) as client:
        start = client.get("/api/auth/google", follow_redirects=False)
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        key = auth.session_key("oauth", state)
        records[key] = value
        result = client.get(
            "/api/auth/google/callback",
            params={"state": state, "code": "x"},
            follow_redirects=False,
        )
        assert redirected(result, f"{WEB}/teacher/login?error=failed")
        assert "timecode_access" not in result.headers.get("set-cookie", "")
        assert logins == []
        assert key not in records


@pytest.fixture
def auth_db(db, monkeypatch):
    """auth가 직접 여는 세션도 테스트 트랜잭션 안에서 돌게 한다."""

    @contextmanager
    def begin():
        with db.begin_nested():
            yield db

    monkeypatch.setattr(auth, "SessionLocal", SimpleNamespace(begin=begin))
    return db


@pytest.mark.parametrize(
    ("identity", "code"),
    [
        ({**IDENTITY, "email": "a@gmail.com", "hd": None}, "domain"),
        ({**IDENTITY, "email": "nobody@bssm.hs.kr"}, "not_in_roster"),
    ],
)
def test_login_rejection_codes(auth_db, identity, code):
    with pytest.raises(auth.LoginError) as error:
        auth.load_account(identity)
    assert error.value.code == code


def test_root_admin_needs_no_school_domain(auth_db, monkeypatch):
    monkeypatch.setattr(auth.get_settings(), "root_admin_emails", "root@example.com")
    root = {"email": "root@example.com", "subject": "root-id", "hd": None}
    assert auth.load_account(root)["roles"] == ["super_admin"]


def client_request(host):
    return Request({"type": "http", "client": (host, 1), "headers": [(b"user-agent", b"x" * 400)]})


def test_login_log_kept_90_days(auth_db, seed):
    old = LoginLog(audience="app", success=True, created_at=datetime.now(UTC) - timedelta(days=91))
    auth_db.add(old)
    auth_db.flush()
    auth.record_login(client_request("10.0.0.7"), "admin", success=True, user_id=seed.admin.id)
    auth.record_login(client_request("not-an-ip"), "app", success=False)
    first, second = auth_db.scalars(select(LoginLog).order_by(LoginLog.id))
    assert (first.user_id, str(first.ip), first.success) == (seed.admin.id, "10.0.0.7", True)
    assert len(first.user_agent) == 300
    assert (second.user_id, second.ip, second.success) == (None, None, False)


def test_login_log_failure_does_not_block(monkeypatch):
    def begin():
        raise OperationalError("insert", {}, Exception("down"))

    monkeypatch.setattr(auth, "SessionLocal", SimpleNamespace(begin=begin))
    auth.record_login(client_request("10.0.0.7"), "admin", success=True, user_id=1)
