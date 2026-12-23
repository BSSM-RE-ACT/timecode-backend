from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.api.routes import ops
from app.core.security import CurrentUser, get_admin_user
from app.main import app
from app.models.tables import ApiToken, BackupRun, ChangeLog, Roster

ROOT = "/api/admin/ops"


@pytest.fixture
def operator(client, seed, monkeypatch):
    actor = CurrentUser(seed.admin.id, seed.admin.email, "root", ["super_admin"])
    monkeypatch.setitem(app.dependency_overrides, get_admin_user, lambda: actor)
    return client


def test_admin_denied(client):
    for route in ("users", "tokens", "health", "backups", "audit"):
        assert client.get(ROOT + "/" + route).status_code == 403
    assert client.get("/api/health/deep").status_code == 403
    assert client.put(ROOT + "/maintenance", json={"enabled": True}).status_code == 403


def test_roles_tokens(operator, seed, db, monkeypatch):
    monkeypatch.setenv("MCP_SIGNING_KEY", "z" * 32)
    target = seed.teacher_user
    roster = Roster(name=target.name, email=target.email, kind="teacher")
    db.add(roster)
    db.flush()
    target.roles = []  # Google consent stores only delegated roles on User.
    target.roster_id = roster.id
    target.consented_at = datetime.now(UTC)
    target.google_subject = "12345"
    db.commit()
    url = ROOT + f"/users/{target.id}/roles"
    assert (
        operator.put(ROOT + f"/users/{seed.admin.id}/roles", json={"roles": []}).status_code == 409
    )
    assert operator.post(ROOT + "/tokens", json={"user_id": target.id}).status_code == 403
    assert operator.put(url, json={"roles": ["admin"]}).json()["roles"] == ["admin", "teacher"]
    assert operator.get(ROOT + "/users", params={"q": target.email}).json()[0]["id"] == target.id

    def create():
        response = operator.post(ROOT + "/tokens", json={"user_id": target.id})
        assert response.status_code == 201
        assert response.headers["cache-control"] == "no-store"
        return response.json()

    issued = create()
    assert issued["token"] not in operator.get(ROOT + "/tokens").text
    assert operator.delete(ROOT + f"/tokens/{issued['id']}").status_code == 204
    other = create()
    assert operator.put(url, json={"roles": []}).status_code == 200
    assert db.get(ApiToken, other["id"]).revoked_at
    revoked = operator.get(ROOT + "/audit?entity=api_tokens&action=revoke").json()
    assert {row["entity_id"] for row in revoked} == {issued["id"], other["id"]}
    assert operator.get(ROOT + "/users", params={"q": target.email}).json()[0]["roles"] == [
        "teacher"
    ]
    logs = operator.get(ROOT + "/audit", params={"entity": "api_tokens", "action": "issue"}).json()
    assert len(logs) == 2
    assert all("token" not in str(row.after) for row in db.scalars(select(ChangeLog)))


def test_maintenance(operator, seed, db):
    url = ROOT + "/maintenance"
    assert not operator.get("/api/maintenance").json()["enabled"]
    state = {"enabled": True, "message": "작업 중"}
    assert operator.put(url, json=state).json() == state
    assert operator.get("/api/maintenance").json() == state
    assert operator.post(ROOT + "/tokens", json={"user_id": seed.admin.id}).status_code == 503
    for endpoint in ("/api/base-slots", "/api/changes"):
        assert operator.post(endpoint, json={}).status_code == 503
    db.rollback()  # TestClient shares one session across requests via the db fixture.
    assert (
        operator.post(
            "/api/admin/import/commit", headers={"If-Match": "x"}, files={"file": ("x.xlsx", b"x")}
        ).status_code
        == 503
    )
    assert operator.get(ROOT + "/users").status_code == 200
    assert operator.put(url, json={"enabled": False}).status_code == 200
    assert not operator.get("/api/maintenance").json()["enabled"]
    assert len(operator.get(ROOT + "/audit?action=maintenance").json()) == 2


def test_health_backups(operator, db, monkeypatch):
    db.add(BackupRun(kind="manual", status="success", size=100))
    db.commit()
    assert operator.get(ROOT + "/backups").json()[0]["size"] == 100
    monkeypatch.setattr(ops, "health_deep", lambda: dict(api="ok", db="ok", redis="error"))
    monkeypatch.setattr(ops.get_settings(), "web_origin", "https://test.invalid")
    monkeypatch.setattr(
        ops.httpx, "get", lambda *a, **kw: ops.httpx.Response(200, json={"status": "ok"})
    )
    assert operator.get(ROOT + "/health").json() == dict(
        api="ok", db="ok", redis="error", tunnel="ok"
    )


def test_root_protection(operator, seed, monkeypatch):
    target = seed.teacher_user
    monkeypatch.setattr(ops.get_settings(), "root_admin_emails", target.email)
    result = operator.put(ROOT + f"/users/{target.id}/roles", json={"roles": []})
    assert result.status_code == 409


def test_public_flag_only(anon):
    assert anon.get("/api/maintenance").json() == {"enabled": False, "message": ""}
    assert anon.get(ROOT + "/users").status_code in (401, 403)
    assert anon.put(ROOT + "/maintenance", json={"enabled": True}).status_code in (401, 403)
