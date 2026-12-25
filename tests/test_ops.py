from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.api.routes import ops
from app.core.security import CurrentUser, get_admin_user
from app.main import app
from app.models.tables import (
    ApiToken,
    BackupRun,
    ChangeLog,
    DeviceSubscription,
    LoginLog,
    PushLog,
    Roster,
)

ROOT = "/api/admin/ops"


@pytest.fixture
def operator(client, seed, monkeypatch):
    actor = CurrentUser(seed.admin.id, seed.admin.email, "root", ["super_admin"])
    monkeypatch.setitem(app.dependency_overrides, get_admin_user, lambda: actor)
    return client


def test_admin_denied(client):
    for route in (
        "users",
        "tokens",
        "health",
        "backups",
        "audit",
        "login-logs",
        "push-logs",
        "subscriptions/summary",
    ):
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
    assert (
        operator.get(ROOT + "/users", params={"q": target.email}).json()[0]["user_id"] == target.id
    )

    def create():
        response = operator.post(ROOT + "/tokens", json={"user_id": target.id})
        assert response.status_code == 201
        assert response.headers["cache-control"] == "no-store"
        return response.json()

    issued = create()
    assert issued["user_name"] == target.name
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
    file = {"location": "timecode-1.dump", "size": 200}
    db.add(BackupRun(kind="auto", status="success", **file))
    db.flush()
    db.add(BackupRun(kind="restore_test", status="failed", **file))
    db.flush()
    db.add(BackupRun(kind="restore_test", status="success", **file))
    db.commit()
    auto, manual = operator.get(ROOT + "/backups").json()
    assert (auto["kind"], auto["restore_test"]["status"]) == ("auto", "success")
    assert (manual["kind"], manual["restore_test"]) == ("manual", None)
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


def test_users_follow_roster(operator, seed, db):
    """로그인한 적 없는 교직원도 명단대로 보이고, 명단에 없는 사용자도 보인다."""
    at = datetime(2099, 3, 2, tzinfo=UTC)
    db.add_all(
        [
            Roster(name="새 선생님", email="New@bssm.hs.kr", kind="staff"),
            Roster(name="명단 이름", email="T@bssm.hs.kr", kind="teacher"),
            LoginLog(user_id=seed.teacher_user.id, audience="app", success=True, created_at=at),
            LoginLog(user_id=seed.teacher_user.id, audience="app", success=False),
        ]
    )
    db.commit()
    rows = {row["email"].lower(): row for row in operator.get(ROOT + "/users").json()}
    new = rows["new@bssm.hs.kr"]
    assert (new["user_id"], new["kind"], new["roles"]) == (None, "staff", ["staff"])
    teacher = rows["t@bssm.hs.kr"]
    assert (teacher["user_id"], teacher["name"]) == (seed.teacher_user.id, "명단 이름")
    assert datetime.fromisoformat(teacher["last_login_at"]) == at
    assert rows["admin@bssm.hs.kr"]["kind"] is None


def test_audit_period_is_korean_days(operator, seed, db):
    def log(created_at):
        row = ChangeLog(
            entity="base_slot",
            entity_id=1,
            action="update",
            before={"memo": "전"},
            after={"memo": "후"},
            user_id=seed.admin.id,
            source="web",
            created_at=created_at,
        )
        db.add(row)
        db.flush()
        return row.id

    log(datetime(2099, 3, 1, 14, 59, tzinfo=UTC))  # 3/1 23:59 KST
    first = log(datetime(2099, 3, 1, 15, 0, tzinfo=UTC))  # 3/2 00:00 KST
    last = log(datetime(2099, 3, 2, 14, 59, tzinfo=UTC))  # 3/2 23:59 KST
    log(datetime(2099, 3, 2, 15, 0, tzinfo=UTC))  # 3/3 00:00 KST
    db.commit()
    period = {"from": "2099-03-02", "to": "2099-03-02"}
    rows = operator.get(ROOT + "/audit", params=period).json()
    assert [row["id"] for row in rows] == [last, first]
    assert (rows[0]["user_name"], rows[0]["before"], rows[0]["after"]) == (
        seed.admin.name,
        {"memo": "전"},
        {"memo": "후"},
    )
    more = operator.get(ROOT + "/audit", params={**period, "before_id": last}).json()
    assert [row["id"] for row in more] == [first]


def test_login_and_push_logs(operator, seed, db):
    before, after = datetime(2099, 3, 1, tzinfo=UTC), datetime(2099, 3, 2, tzinfo=UTC)
    db.add_all(
        [
            LoginLog(user_id=seed.admin.id, audience="admin", success=True, created_at=before),
            LoginLog(
                user_id=seed.admin.id,
                audience="admin",
                success=True,
                ip="10.0.0.7",
                created_at=after,
            ),
            LoginLog(audience="app", success=False, created_at=after),
            PushLog(target="device", group_id=seed.g1.id, sent=3, failed=1, created_at=after),
            PushLog(target="user", sent=1, failed=0, created_at=before),
        ]
    )
    db.commit()
    params = {"from": "2099-03-02"}
    logins = operator.get(ROOT + "/login-logs", params=params).json()
    assert [(row["user_name"], row["ip"], row["success"]) for row in logins] == [
        (None, None, False),
        (seed.admin.name, "10.0.0.7", True),
    ]
    mine = operator.get(ROOT + "/login-logs", params={**params, "user_id": seed.admin.id}).json()
    assert len(mine) == 1
    (push,) = operator.get(ROOT + "/push-logs", params=params).json()
    assert (push["group_name"], push["sent"], push["failed"]) == (seed.g1.name, 3, 1)


def test_subscription_summary(operator, seed, db):
    db.add_all(
        [
            DeviceSubscription(push_token="a" * 64, platform="ios", group_ids=[seed.g1.id]),
            DeviceSubscription(
                push_token="b" * 64, platform="ios", group_ids=[seed.g1.id, seed.g2.id]
            ),
        ]
    )
    db.commit()
    assert operator.get(ROOT + "/subscriptions/summary").json() == {
        "total": 2,
        "groups": [
            {"group_id": seed.g1.id, "group_name": seed.g1.name, "devices": 2},
            {"group_id": seed.g2.id, "group_name": seed.g2.name, "devices": 1},
        ],
    }


def test_root_admin_token_without_school_email(operator, seed, db, monkeypatch):
    """루트 관리자는 학교 도메인·명단에 없어도 토큰을 받는다."""
    monkeypatch.setenv("MCP_SIGNING_KEY", "z" * 32)
    seed.admin.email = "root@example.com"
    seed.admin.consented_at = datetime.now(UTC)
    seed.admin.google_subject = "root"
    db.commit()
    body = {"user_id": seed.admin.id}
    assert operator.post(ROOT + "/tokens", json=body).status_code == 403
    monkeypatch.setattr(ops.get_settings(), "root_admin_emails", "root@example.com")
    assert operator.post(ROOT + "/tokens", json=body).status_code == 201
