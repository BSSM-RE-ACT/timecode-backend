import json
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.api.routes import auth
from app.main import app

ADMIN = "https://timecode-admin.bssm.dev"
WEB = "https://timecode.bssm.dev"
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
    return records, account


def google_callback(client, origin, prefix):
    start = client.get(f"{origin}{prefix}/google", follow_redirects=False)
    assert start.status_code == 302
    query = parse_qs(urlsplit(start.headers["Location"]).query)
    assert query["redirect_uri"] == [f"{origin}{prefix}/google/callback"]
    return client.get(
        f"{origin}{prefix}/google/callback",
        params={"code": "test-code", "state": query["state"][0]},
    )


def test_consent_and_separate_admin_session(login_services):
    records, account = login_services
    with TestClient(app) as client:
        callback = google_callback(client, WEB, "/api/auth")
        assert callback.json() == {"consent_required": True}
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
        assert admin_login.status_code == 200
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
        assert response.status_code == 403
        assert records == {}


def test_admin_consent_issues_admin_session(login_services):
    records, account = login_services
    with TestClient(app) as client:
        callback = google_callback(client, ADMIN, "/api/admin/auth")
        assert callback.json() == {"consent_required": True}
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
        assert google_callback(client, ADMIN, "/api/admin/auth").status_code == 200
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
            f"{ADMIN}/api/admin/auth/google/callback", params={"code": "test-code", "state": state}
        )
        assert result.status_code == 403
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
        result = client.get("/api/auth/google/callback", params={"state": state, "code": "x"})
        assert result.status_code == 400
        assert key not in records
