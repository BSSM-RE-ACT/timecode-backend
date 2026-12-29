"""기준 데이터 CRUD (TCB-40)."""

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import (
    ChangeLog,
    DeviceSubscription,
    Group,
    GroupParent,
    GroupType,
    Holiday,
    Period,
    Roster,
    Teacher,
)
from app.services.master import RESOURCES
from tests.test_conflicts import MON, add_slot

ADMIN = "/api/admin"
PERIODS = [
    {"number": 1, "start_time": "08:40", "end_time": "09:30"},
    {"number": 2, "start_time": "09:40", "end_time": "10:30"},
]


def post(client: TestClient, name: str, body: dict[str, Any], status: int = 201) -> Any:
    res = client.post(f"{ADMIN}/{name}", json=body)
    assert res.status_code == status, res.text
    return res.json()


def patch(client: TestClient, path: str, body: dict[str, Any], status: int = 200) -> Any:
    res = client.patch(f"{ADMIN}/{path}", json=body)
    assert res.status_code == status, res.text
    return res.json()


def delete(client: TestClient, path: str, status: int = 204) -> Any:
    res = client.delete(f"{ADMIN}/{path}")
    assert res.status_code == status, res.text
    return res.json() if res.content else None


CASES: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "terms": (
        {"code": "2098-1", "start_date": "2098-03-01", "end_date": "2098-07-31"},
        {"end_date": "2098-07-20"},
    ),
    "teachers": ({"name": "새교사", "subjects": ["수학"]}, {"subjects": ["수학", "통계"]}),
    "rooms": ({"name": "음악실", "is_special": True}, {"name": "음악실2"}),
    "subjects": ({"name": "새과목"}, {"name": "새과목2"}),
    "groups": (
        {"code": "9-9", "type": "class", "grade": 3, "name": "3학년 9반", "home_room_id": None},
        {"grade": 2},
    ),
    "roster": ({"email": "new@bssm.hs.kr", "name": "새사람", "kind": "teacher"}, {"kind": "staff"}),
    "holidays": ({"date": "2099-05-05", "name": "어린이날"}, {"name": "휴일"}),
}


@pytest.mark.parametrize("name", CASES)
def test_crud(client: TestClient, seed: SimpleNamespace, db: Session, name: str) -> None:
    body, change = CASES[name]
    made = post(client, name, body)
    assert made.items() >= (body | {"version": 1}).items()
    assert made in client.get(f"{ADMIN}/{name}").json()
    item = f"{name}/{made.get('id') or made['date']}"

    updated = patch(client, item, {**change, "version": 1})
    assert updated == made | change | {"version": 2}
    assert "먼저 수정" in patch(client, item, {**change, "version": 1}, 409)["detail"]
    assert "먼저 수정" in delete(client, f"{item}?version=1", 409)["detail"]
    delete(client, f"{item}?version=2")
    delete(client, item, 404)

    logs = db.scalars(select(ChangeLog).order_by(ChangeLog.id)).all()
    assert [x.action for x in logs] == ["create", "update", "delete"]
    assert (logs[1].before, logs[1].after) == (made, updated)
    assert {x.user_id for x in logs} == {seed.admin.id}


def test_permissions(teacher_client: TestClient, anon: TestClient) -> None:
    for name in RESOURCES:
        assert teacher_client.get(f"{ADMIN}/{name}").status_code == 403
        assert teacher_client.post(f"{ADMIN}/{name}", json={}).status_code == 403


def test_required_values(client: TestClient, seed: SimpleNamespace) -> None:
    room = f"rooms/{seed.room.id}"
    patch(client, room, {"name": "이름"}, 422)  # version 없음
    patch(client, room, {"name": "  ", "version": 1}, 422)
    assert "필수" in patch(client, room, {"name": None, "version": 1}, 422)["detail"]
    assert "이미 존재" in post(client, "rooms", {"name": "테스트실"}, 409)["detail"]


# ---------- 학기·교시표 ----------
def test_terms(client: TestClient, seed: SimpleNamespace) -> None:
    body = {"code": "2099-2", "start_date": "2099-07-31", "end_date": "2099-12-31"}
    assert "2099-1 학기와" in post(client, "terms", body, 409)["detail"]
    post(client, "terms", {**body, "start_date": "2100-01-01"}, 422)
    item = f"terms/{seed.term.id}"
    message = patch(client, item, {"start_date": "2099-08-01", "version": 1}, 422)["detail"]
    assert message == "종료일은 시작일보다 늦어야 합니다"


def test_period_sets(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    body = {"term_id": seed.term.id, "name": "기본", "periods": PERIODS}
    made = post(client, "period-sets", body)
    assert made["periods"] == PERIODS
    assert "이미" in post(client, "period-sets", body, 409)["detail"]
    post(client, "period-sets", {**body, "term_id": 0}, 404)

    add_slot(db, seed, 2, [seed.g1], [seed.t1])
    item = f"period-sets/{made['id']}"
    ids = {p.number: p.id for p in db.scalars(select(Period))}
    moved = [{**PERIODS[0], "end_time": "09:20"}, PERIODS[1]]
    updated = patch(client, item, {"periods": moved, "version": 1})
    assert (updated["periods"], updated["version"]) == (moved, 2)
    assert {p.number: p.id for p in db.scalars(select(Period))} == ids

    gone = {"periods": PERIODS[:1], "version": 2}
    assert "2교시는" in patch(client, item, gone, 409)["detail"]
    assert "지울 수 없습니다" in delete(client, item, 409)["detail"]
    assert "바꿀 수 없습니다" in patch(client, item, {"name": "단축", "version": 2}, 422)["detail"]


@pytest.mark.parametrize(
    "periods",
    [
        [],
        [{"number": 1, "start_time": "09:30", "end_time": "09:30"}],
        [PERIODS[0], PERIODS[0]],
        [PERIODS[0], {"number": 2, "start_time": "09:20", "end_time": "10:10"}],
        [{"number": 12, "start_time": "09:20", "end_time": "10:10"}],
        [{"number": 1, "start_time": "08:40:30", "end_time": "09:30"}],
    ],
)
def test_bad_periods(client: TestClient, seed: SimpleNamespace, periods: list[Any]) -> None:
    body = {"term_id": seed.term.id, "name": "단축", "periods": periods}
    post(client, "period-sets", body, 422)


# ---------- 날짜별 ----------
def test_day_schedules(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    names = ("기본", "단축", "시험")
    basic, short, exam = (
        post(client, "period-sets", {"term_id": seed.term.id, "name": n, "periods": PERIODS})["id"]
        for n in names
    )
    body = {"date": str(MON), "period_set_id": short}
    made = post(client, "day-schedules", body)
    assert made == body | {"version": 1}
    assert "이미" in post(client, "day-schedules", body, 409)["detail"]
    post(client, "day-schedules", {**body, "date": "2098-03-02"}, 422)
    item = f"day-schedules/{MON}"
    assert patch(client, item, {"period_set_id": exam, "version": 1})["period_set_id"] == exam
    assert "쓰는 날" in delete(client, f"period-sets/{exam}", 409)["detail"]
    delete(client, f"period-sets/{short}")
    late = {"start_date": "2099-04-01", "version": 1}
    assert str(MON) in patch(client, f"terms/{seed.term.id}", late, 409)["detail"]
    delete(client, item)
    assert client.get(f"{ADMIN}/day-schedules").json() == []


def test_holiday_can_be_undone(client: TestClient, db: Session) -> None:
    def names() -> list[str]:
        db.expire_all()
        return list(db.scalars(select(Holiday.name)))

    post(client, "holidays", {"date": str(MON), "name": "휴일"})
    assert "이미 휴일" in post(client, "holidays", {"date": str(MON), "name": "x"}, 409)["detail"]
    patch(client, f"holidays/{MON}", {"name": "개교기념일", "version": 1})
    delete(client, f"holidays/{MON}")
    for expected in (["개교기념일"], ["휴일"], []):
        assert client.post(f"{ADMIN}/undo").status_code == 204
        assert names() == expected
    assert client.post(f"{ADMIN}/redo").status_code == 204
    assert names() == ["휴일"]

    logs = client.get(f"{ADMIN}/logs", params={"entity": "holiday"}).json()
    assert logs[0]["entity_id"] == int(MON.strftime("%Y%m%d"))
    assert logs[0]["can_revert"]
    assert client.post(f"{ADMIN}/logs/{logs[0]['id']}/revert").status_code == 204
    assert names() == []


def test_removing_holiday_checks_the_day(
    client: TestClient, seed: SimpleNamespace, db: Session
) -> None:
    """휴일로 가려져 있던 겹침이 드러나면 지울 수 없다."""
    post(client, "holidays", {"date": str(MON), "name": "휴일"})
    for group in (seed.g1, seed.g2):
        add_slot(db, seed, 1, [group], [seed.t1])
    assert "김선생" in delete(client, f"holidays/{MON}", 409)["detail"]
    assert db.get(Holiday, MON) is not None


# ---------- 학급·교사·명단 ----------
def test_groups(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    course = Group(code="코딩", type=GroupType.afterschool, name="코딩")
    major = Group(code="SW-A", type=GroupType.major, grade=1, name="SW")
    db.add_all([course, major])
    db.flush()
    db.add(GroupParent(group_id=major.id, parent_group_id=seed.g1.id))
    db.add(DeviceSubscription(push_token="x", platform="web", group_ids=[seed.g1.id, major.id]))
    db.commit()
    listed = {g["id"] for g in client.get(f"{ADMIN}/groups").json()}
    assert listed == {seed.g1.id, seed.g2.id, major.id}
    patch(client, f"groups/{course.id}", {"name": "x", "version": 1}, 404)
    delete(client, f"groups/{course.id}", 404)

    assert (
        "유형"
        in patch(client, f"groups/{major.id}", {"type": "class", "version": 1}, 409)["detail"]
    )
    delete(client, f"groups/{seed.g1.id}", 409)  # 분반의 소속반
    delete(client, f"groups/{major.id}")
    db.expire_all()
    assert db.scalar(select(DeviceSubscription.group_ids)) == [seed.g1.id]


def test_home_room_conflict(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    add_slot(db, seed, 1, [seed.g1], [seed.t1])
    add_slot(db, seed, 1, [seed.g2], [seed.t2])
    room = {"home_room_id": seed.room.id}
    patch(client, f"groups/{seed.g1.id}", {**room, "version": 1})
    res = patch(client, f"groups/{seed.g2.id}", {**room, "version": 1}, 409)
    assert {c["code"] for c in res["conflicts"]} == {"room_double"}
    patch(client, f"groups/{seed.g2.id}", {"home_room_id": 0, "version": 1}, 404)


def test_homeroom_teacher(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    g1, g2, t1 = f"groups/{seed.g1.id}", f"groups/{seed.g2.id}", seed.t1.id
    made = patch(client, g1, {"homeroom_teacher_id": t1, "version": 1})
    assert made["homeroom_teacher_id"] == t1
    # 담임을 보내지 않은 수정은 담임을 그대로 둔다
    assert patch(client, g1, {"name": "새 이름", "version": 2})["homeroom_teacher_id"] == t1

    taken = patch(client, g2, {"homeroom_teacher_id": t1, "version": 1}, 409)
    assert "새 이름 담임" in taken["detail"]
    patch(client, g2, {"homeroom_teacher_id": 0, "version": 1}, 404)
    major = {"code": "SW-B", "type": "major", "grade": 1, "name": "SW"}
    post(client, "groups", {**major, "homeroom_teacher_id": seed.t2.id}, 422)
    delete(client, f"teachers/{t1}", 409)

    assert (
        patch(client, g1, {"homeroom_teacher_id": None, "version": 3})["homeroom_teacher_id"]
        is None
    )
    patch(client, g2, {"homeroom_teacher_id": t1, "version": 1})


def test_roster(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    body = {"email": " New@BSSM.hs.kr", "name": "새사람", "kind": "teacher"}
    made = post(client, "roster", body)
    assert (made["email"], made["user_id"]) == ("new@bssm.hs.kr", None)
    assert "이미 명단" in post(client, "roster", {**body, "email": "new@bssm.hs.kr"}, 409)["detail"]
    post(client, "roster", {**body, "email": "new@example.com"}, 422)

    seed.teacher_user.roster_id = made["id"]
    db.commit()
    teacher = post(client, "teachers", {"name": "연결", "roster_id": made["id"]})
    assert (
        "이미 다른"
        in post(client, "teachers", {"name": "또", "roster_id": made["id"]}, 409)["detail"]
    )
    item = f"roster/{made['id']}"
    [row] = client.get(f"{ADMIN}/roster").json()
    assert row["user_id"] == seed.teacher_user.id
    assert "구분" in patch(client, item, {"kind": "staff", "version": 1}, 409)["detail"]
    assert "연결을 먼저" in delete(client, item, 409)["detail"]

    patch(client, f"teachers/{teacher['id']}", {"roster_id": None, "version": 1})
    delete(client, item)
    db.expire_all()
    assert seed.teacher_user.roster_id is None


def test_roster_from_upload_keeps_its_email(client: TestClient, db: Session) -> None:
    """엑셀로 들어온 다른 도메인의 이메일이 있어도 이름은 고칠 수 있다."""
    roster = Roster(email="old@example.com", name="예전", kind="teacher")
    db.add(roster)
    db.commit()
    assert patch(client, f"roster/{roster.id}", {"name": "새", "version": 1})["name"] == "새"


def test_teacher_in_use(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    add_slot(db, seed, 1, [seed.g1], [seed.t1])
    for path in (f"teachers/{seed.t1.id}", f"subjects/{seed.math.id}", f"terms/{seed.term.id}"):
        assert "쓰고 있어" in delete(client, path, 409)["detail"]
    assert db.get(Teacher, seed.t1.id) is not None
