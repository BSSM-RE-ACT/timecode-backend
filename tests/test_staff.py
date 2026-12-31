"""교직원 한 화면: 교사 + 로그인 명단 + 권한 (TCB-58)."""

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.routes import auth
from app.core.security import CurrentUser, get_admin_user
from app.main import app
from app.models.tables import ChangeLog, Roster, Teacher, User
from tests.test_admin_sessions import auth_db  # noqa: F401
from tests.test_conflicts import add_slot

URL = "/api/admin/staff"
NEW = {"name": "새교사", "email": "new@bssm.hs.kr", "kind": "teacher", "subjects": ["수학"]}


@pytest.fixture
def boss(client: TestClient, seed: SimpleNamespace, monkeypatch: Any) -> TestClient:
    actor = CurrentUser(seed.admin.id, seed.admin.email, "최고", ["super_admin"])
    monkeypatch.setitem(app.dependency_overrides, get_admin_user, lambda: actor)
    return client


def call(client: TestClient, method: str, path: str = "", body: Any = None, status: int = 200):
    res = client.request(method, URL + path, json=body)
    assert res.status_code == status, res.text
    return res.json() if res.content else None


def put(client: TestClient, person: dict[str, Any], status: int = 200, **change: Any) -> Any:
    return call(client, "PUT", f"/{person['key']}", person | change, status)


def remove(client: TestClient, p: dict[str, Any], status: int = 204) -> Any:
    query = "&".join(f"{k}={p[k]}" for k in ("teacher_version", "roster_version") if p[k])
    return call(client, "DELETE", f"/{p['key']}?{query}", None, status)


def level(client: TestClient, person: dict[str, Any], value: str, status: int = 200) -> Any:
    return call(client, "PUT", f"/{person['roster_id']}/level", {"level": value}, status)


def test_teacher_and_roster_saved_together(client: TestClient, db: Session) -> None:
    made = call(client, "POST", "", {**NEW, "email": " New@BSSM.hs.kr"}, 201)
    assert made.items() >= {**NEW, "level": "none", "logged_in": False}.items()
    assert db.get(Teacher, made["teacher_id"]).roster_id == made["roster_id"]
    assert made in call(client, "GET")

    edited = put(client, made, name="바뀐이름")
    assert db.get(Roster, made["roster_id"]).name == "바뀐이름"
    assert "먼저 수정" in put(client, made, 409)["detail"]
    assert put(client, edited) == edited  # 바뀐 것이 없으면 이력도 남기지 않는다

    logs = [(x.entity, x.action) for x in db.scalars(select(ChangeLog).order_by(ChangeLog.id))]
    assert logs == [
        ("rosters", "create"),
        ("teachers", "create"),
        ("rosters", "update"),
        ("teachers", "update"),
    ]
    remove(client, made, 409)
    remove(client, edited)
    assert db.scalar(select(Roster).where(Roster.email == NEW["email"])) is None


def test_failure_saves_nothing(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    detail = call(client, "POST", "", {**NEW, "name": seed.t1.name}, 409)["detail"]
    assert "이미 있습니다" in detail
    assert db.scalar(select(Roster).where(Roster.email == NEW["email"])) is None
    call(client, "POST", "", {**NEW, "email": "x@example.com"}, 422)
    call(client, "POST", "", {**NEW, "kind": "staff", "email": ""}, 422)


def test_email_links_existing_roster(
    client: TestClient, seed: SimpleNamespace, db: Session
) -> None:
    """시간표에서 온 교사에 이메일을 넣으면, 따로 올라와 있던 명단과 한 사람이 된다."""
    roster = Roster(name=seed.t1.name, email="kim@bssm.hs.kr", kind="teacher")
    db.add(roster)
    db.commit()
    before = call(client, "GET")
    person = next(p for p in before if p["teacher_id"] == seed.t1.id)
    assert person["email"] is None
    linked = put(client, person, email="kim@bssm.hs.kr")
    assert linked["roster_id"] == roster.id
    assert len(call(client, "GET")) == len(before) - 1

    other = next(p for p in before if p["teacher_id"] == seed.t2.id)
    assert "이미 명단" in put(client, other, 409, email="kim@bssm.hs.kr")["detail"]

    cleared = put(client, linked, email="")
    assert (cleared["key"], cleared["email"], cleared["roster_id"]) == (person["key"], None, None)


def test_kind_change(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    person = call(client, "POST", "", NEW, 201)
    staff = put(client, person, kind="staff")
    assert (staff["teacher_id"], staff["roster_id"]) == (None, person["roster_id"])
    assert put(client, staff, kind="teacher")["teacher_id"]

    add_slot(db, seed, 1, [seed.g1], [seed.t1])
    busy = next(p for p in call(client, "GET") if p["teacher_id"] == seed.t1.id)
    detail = put(client, busy, 409, kind="staff", email="kim@bssm.hs.kr")["detail"]
    assert "직원으로 바꿀 수 없" in detail
    assert "수업이 있어" in remove(client, busy, 409)["detail"]


def test_homeroom_teacher_is_explained(
    client: TestClient, seed: SimpleNamespace, db: Session
) -> None:
    person = call(client, "POST", "", NEW, 201)
    seed.g1.homeroom_teacher_id = person["teacher_id"]
    db.commit()
    assert f"{seed.g1.code} 담임" in remove(client, person, 409)["detail"]
    assert f"{seed.g1.code} 담임" in put(client, person, 409, kind="staff")["detail"]


def test_level_before_first_login(boss: TestClient, auth_db: Session) -> None:  # noqa: F811
    person = call(boss, "POST", "", NEW, 201)
    assert level(boss, person, "admin")["level"] == "admin"
    # 권한을 먼저 지정한 뒤 이메일 오타를 고쳐도 따라간다
    moved = put(boss, person, email="fixed@bssm.hs.kr")
    assert (moved["level"], moved["logged_in"]) == ("admin", False)

    identity = {"email": "fixed@bssm.hs.kr", "subject": "new-id", "hd": "bssm.hs.kr"}
    account = auth.load_account(identity, sync_profile=True)
    assert set(account["roles"]) == {"teacher", "admin"}
    assert account["consent_required"]
    account = auth.load_account(identity, accept_consent=True)
    assert set(account["roles"]) == {"teacher", "admin"}
    assert not account["consent_required"]
    [row] = [p for p in call(boss, "GET") if p["key"] == person["key"]]
    assert row["logged_in"]


def test_level_follows_changed_school_email(boss: TestClient, auth_db: Session) -> None:  # noqa: F811
    person = call(boss, "POST", "", NEW, 201)
    old = {"email": NEW["email"], "subject": "same-id", "hd": "bssm.hs.kr"}
    user_id = auth.load_account(old, accept_consent=True)["id"]
    moved = put(boss, person, email="changed@bssm.hs.kr")
    level(boss, moved, "super_admin")
    account = auth.load_account({**old, "email": "changed@bssm.hs.kr"}, sync_profile=True)
    assert account["id"] == user_id
    assert "super_admin" in account["roles"]


def test_removed_person_loses_level(boss: TestClient, db: Session) -> None:
    person = call(boss, "POST", "", NEW, 201)
    level(boss, person, "super_admin")
    remove(boss, person)
    assert call(boss, "POST", "", NEW, 201)["level"] == "none"


def test_only_super_admin_touches_admins(
    boss: TestClient, seed: SimpleNamespace, monkeypatch: Any
) -> None:
    person = call(boss, "POST", "", NEW, 201)
    level(boss, person, "super_admin")
    actor = CurrentUser(seed.admin.id, seed.admin.email, "관리자", ["admin"])
    monkeypatch.setitem(app.dependency_overrides, get_admin_user, lambda: actor)
    level(boss, person, "none", 403)
    # 권한이 지정된 이메일을 자기가 쓰는 계정으로 돌려 권한을 얻지 못한다
    put(boss, person, 403, email="mine@bssm.hs.kr")
    put(boss, person, 403, email="")
    remove(boss, person, 403)
    assert put(boss, person, subjects=["과학"])["level"] == "super_admin"


def test_self_and_root_are_protected(
    boss: TestClient, seed: SimpleNamespace, db: Session, monkeypatch: Any
) -> None:
    monkeypatch.setattr(auth.get_settings(), "root_admin_emails", "root@example.com")
    db.add(User(email="root@example.com", name="루트", roles=[]))
    db.commit()
    me = call(boss, "POST", "", {**NEW, "kind": "staff", "email": seed.admin.email}, 201)
    level(boss, me, "none", 409)
    remove(boss, me, 409)
    [root] = [p for p in call(boss, "GET") if p["root"]]
    assert (root["kind"], root["level"], root["roster_id"]) == (None, "super_admin", None)
    put(boss, root | {"kind": "staff"}, 404)


def test_admin_only(teacher_client: TestClient) -> None:
    call(teacher_client, "GET", "", None, 403)
