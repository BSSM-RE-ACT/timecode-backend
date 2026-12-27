"""방과후 강좌 편성과 묶음 단위 변경."""

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_viewer
from app.api.routes import targets, timetable
from app.main import app
from app.models.tables import (
    BaseSlot,
    Change,
    ChangeLog,
    DaySchedule,
    Group,
    Period,
    PeriodSet,
    Subject,
)
from tests.test_conflicts import add_slot

COURSES = "/api/afterschool/courses"
CHANGES = "/api/afterschool/changes"
MON = dt.date(2099, 3, 9)


def periods(db: Session, term_id: int, name: str, numbers: range) -> PeriodSet:
    found = PeriodSet(term_id=term_id, name=name)
    db.add(found)
    db.flush()
    db.add_all(
        Period(period_set_id=found.id, number=n, start_time=dt.time(8 + n), end_time=dt.time(9 + n))
        for n in numbers
    )
    db.commit()
    return found


@pytest.fixture
def school(db: Session, seed: SimpleNamespace) -> SimpleNamespace:
    periods(db, seed.term.id, "기본", range(1, 12))
    return seed


def session(**kw: object) -> dict[str, object]:
    return {
        "weekday": 1,
        "block": 1,
        "effective_from": "2099-03-02",
        "effective_to": "2099-06-30",
        "teacher_ids": [],
        "room_id": None,
        **kw,
    }


def course(s: SimpleNamespace, name: str = "로봇 제작", *sessions: dict, **kw: object) -> dict:
    return {"term_id": s.term.id, "name": name, "sessions": list(sessions) or [session()], **kw}


def create(client: TestClient, body: dict) -> dict[str, Any]:
    res = client.post(COURSES, json=body)
    assert res.status_code == 201, res.text
    return res.json()


def slots(db: Session) -> list[tuple[int, int]]:
    q = select(BaseSlot.weekday, BaseSlot.period_number).order_by(
        BaseSlot.weekday, BaseSlot.period_number
    )
    return [tuple(row) for row in db.execute(q)]


def test_course_is_saved_as_pairs(client: TestClient, school: SimpleNamespace, db: Session) -> None:
    made = create(
        client,
        course(
            school,
            "로봇 제작",
            session(teacher_ids=[school.t1.id], room_id=school.room.id),
            session(weekday=3, block=2),
            grade=2,
        ),
    )
    assert (made["name"], made["grade"]) == ("로봇 제작", 2)
    assert [(x["weekday"], x["block"]) for x in made["sessions"]] == [(1, 1), (3, 2)]
    assert made["sessions"][0]["teachers"] == [{"id": school.t1.id, "name": "김선생"}]
    assert slots(db) == [(1, 8), (1, 9), (3, 10), (3, 11)]
    assert db.scalar(select(Subject.name).where(Subject.name == "로봇 제작"))
    logged = db.execute(select(ChangeLog.entity, func.count()).group_by(ChangeLog.entity)).all()
    assert dict(map(tuple, logged)) == {"groups": 1, "subjects": 1, "base_slot": 4}
    # 반 선택 목록이 아니라 강좌라서 반 단위 기본 시간표로는 못 고친다
    slot_id = db.scalar(select(BaseSlot.id).limit(1))
    assert client.delete(f"/api/base-slots/{slot_id}").status_code == 422
    assert client.patch(f"/api/base-slots/{slot_id}", json={"version": 1}).status_code == 422


def test_update_and_delete(client: TestClient, school: SimpleNamespace, db: Session) -> None:
    made = create(client, course(school, "로봇 제작", session(), session(weekday=3)))
    url = f"{COURSES}/{made['id']}"
    kept = db.scalar(select(BaseSlot.id).where(BaseSlot.weekday == 1, BaseSlot.period_number == 8))
    body = course(
        school, "로봇 설계", session(teacher_ids=[school.t1.id]), session(weekday=5, block=2)
    )
    res = client.put(url, json={**body, "revision": made["revision"]})
    assert res.status_code == 200, res.text
    assert res.json()["name"] == "로봇 설계"
    assert slots(db) == [(1, 8), (1, 9), (5, 10), (5, 11)]
    assert db.scalar(select(BaseSlot.version).where(BaseSlot.id == kept)) == 2
    # 예전 값으로는 저장도 삭제도 안 된다
    assert client.put(url, json={**body, "revision": made["revision"]}).status_code == 409
    query = {"term_id": school.term.id, "revision": made["revision"]}
    assert client.delete(url, params=query).status_code == 409

    cancel = {"date": str(MON), "block": 1, "group_id": made["id"], "type": "cancel"}
    assert client.post(CHANGES, json=cancel).status_code == 201
    query["revision"] = res.json()["revision"]
    assert client.delete(url, params=query).status_code == 204
    assert slots(db) == []
    assert db.scalar(select(func.count()).select_from(Change)) == 0
    assert db.get(Group, made["id"]) is None


@pytest.mark.parametrize(
    "bad",
    [
        {"effective_to": "2099-03-01"},
        {"effective_to": "2099-12-31"},
        {"block": 3},
        {"weekday": 6},
    ],
)
def test_bad_sessions(client: TestClient, school: SimpleNamespace, bad: dict) -> None:
    assert client.post(COURSES, json=course(school, "강좌", session(**bad))).status_code == 422
    assert (
        client.post(COURSES, json=course(school, "강좌", session(), session())).status_code == 422
    )


def test_periods_must_exist(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    periods(db, seed.term.id, "기본", range(1, 10))
    create(client, course(seed))
    res = client.post(COURSES, json=course(seed, "다른 강좌", session(block=2)))
    assert res.status_code == 422
    assert "방과후2" in res.json()["detail"]


def test_conflicts(client: TestClient, school: SimpleNamespace) -> None:
    taken = {"teacher_ids": [school.t1.id], "room_id": school.room.id}
    create(client, course(school, "로봇 제작", session(**taken, effective_to="2099-04-30")))
    for clash in ({"teacher_ids": [school.t1.id]}, {"room_id": school.room.id}):
        res = client.post(COURSES, json=course(school, "코딩", session(**clash)))
        assert res.status_code == 409
        assert "로봇 제작" in res.json()["detail"]
    # 같은 이름은 못 쓰고, 반 이름과도 겹칠 수 없다
    assert client.post(COURSES, json=course(school)).status_code == 409
    assert client.post(COURSES, json=course(school, school.g1.code)).status_code == 409
    # 교사·교실만 다르면 같은 시간에 열려도 되고, 기간이 안 겹치면 같은 교사·교실도 된다
    create(client, course(school, "코딩", session(teacher_ids=[school.t2.id])))
    create(client, course(school, "제빵", session(**taken, effective_from="2099-05-01")))


def test_change_covers_both_periods(
    client: TestClient, school: SimpleNamespace, db: Session
) -> None:
    made = create(client, course(school, "로봇 제작", session(teacher_ids=[school.t1.id])))
    body = {
        "date": str(MON),
        "block": 1,
        "group_id": made["id"],
        "type": "substitute",
        "new_teacher_id": school.t2.id,
    }
    assert client.post(f"{CHANGES}/validate", json=body).json()["ok"]
    res = client.post(CHANGES, json=body)
    assert res.status_code == 201, res.text
    first, second = res.json()["changes"]
    assert [first["period_number"], second["period_number"]] == [8, 9]
    assert first["swap_pair_id"] == second["swap_pair_id"]
    assert res.json()["warnings"] == []

    url = f"{CHANGES}/{first['swap_pair_id']}"
    room = {**body, "type": "room", "room_id": school.room.id, "new_teacher_id": None}
    res = client.put(url, json={**room, "version": 1})
    assert res.status_code == 200, res.text
    assert [(c["type"], c["version"]) for c in res.json()] == [("room", 2)] * 2
    assert client.put(url, json={**room, "version": 1}).status_code == 409

    # 정규 변경 API로는 강좌를 못 바꾸고, 하나를 지우면 짝도 지워진다
    one = {"date": str(MON), "scope": "group", "group_id": made["id"], "type": "cancel"}
    assert client.post("/api/changes", json=one).status_code == 422
    assert (
        client.patch(f"/api/changes/{first['id']}", json={"version": 2, "memo": "x"}).status_code
        == 422
    )
    assert client.delete(f"/api/changes/{second['id']}").status_code == 204
    assert db.scalar(select(func.count()).select_from(Change)) == 0


def test_change_is_only_for_courses(client: TestClient, school: SimpleNamespace) -> None:
    body = {"date": str(MON), "block": 1, "group_id": school.g1.id, "type": "cancel"}
    assert client.post(CHANGES, json=body).status_code == 422


def test_substitute_conflict(client: TestClient, school: SimpleNamespace) -> None:
    made = create(client, course(school, "로봇 제작", session(teacher_ids=[school.t1.id])))
    create(client, course(school, "코딩", session(teacher_ids=[school.t2.id])))
    body = {"date": str(MON), "block": 1, "group_id": made["id"], "type": "substitute"}
    res = client.post(CHANGES, json={**body, "new_teacher_id": school.t2.id})
    assert res.status_code == 409
    assert {c["code"] for c in res.json()["conflicts"]} == {"teacher_double"}


def board(client: TestClient) -> tuple[list[int], list[str], list[str]]:
    data = client.get("/api/timetable/board", params={"week": str(MON)}).json()
    cells = data["days"][0]["cells"]
    names = [g["name"] for g in data["groups"] if g["type"] == "afterschool"]
    return [c["period_number"] for c in cells], [c["status"] for c in cells], names


def test_day_without_afterschool_periods(
    client: TestClient, school: SimpleNamespace, db: Session
) -> None:
    create(client, course(school))
    assert board(client) == ([8, 9], ["normal"] * 2, ["로봇 제작"])
    # 전교 종일 행사는 방과후에도 걸린다
    client.post("/api/changes", json={"date": str(MON), "scope": "all", "type": "event"})
    assert board(client)[1] == ["event"] * 2
    # 그날 교시표에 8교시부터가 없으면 방과후도 없다
    short = periods(db, school.term.id, "단축", range(1, 8))
    db.add(DaySchedule(date=MON, period_set_id=short.id))
    db.commit()
    assert board(client) == ([], [], [])


def test_free_and_hours(client: TestClient, school: SimpleNamespace) -> None:
    create(client, course(school, "로봇 제작", session(teacher_ids=[school.t1.id])))
    free = client.get("/api/free/teachers", params={"date": str(MON)}).json()["periods"]
    assert [p["period_number"] for p in free] == list(range(1, 12))
    names = {p["period_number"]: [t["name"] for t in p["teachers"]] for p in free}
    assert "김선생" not in names[8] and "김선생" in names[10]

    span = {"date_from": str(MON), "date_to": str(MON)}
    hours = client.get("/api/stats/hours", params=span).json()["teachers"]
    mine = next(t for t in hours if t["teacher_id"] == school.t1.id)
    assert (mine["base"], mine["actual"], mine["afterschool"]) == (0, 0, 2)


def test_undo_and_revert(client: TestClient, school: SimpleNamespace, db: Session) -> None:
    """강좌 저장은 과목·강좌·두 교시가 한 작업, 변경은 두 교시가 한 작업이다."""
    made = create(client, course(school))
    log = client.get("/api/admin/logs").json()[0]
    cancel = {"date": str(MON), "block": 1, "group_id": made["id"], "type": "cancel"}
    assert client.post(CHANGES, json=cancel).status_code == 201
    assert client.post("/api/admin/undo").status_code == 204
    assert db.scalar(select(func.count()).select_from(Change)) == 0

    def exists() -> bool:
        subject = select(Subject).where(Subject.name == "로봇 제작")
        db.expire_all()
        return bool(slots(db)) and db.get(Group, made["id"]) and db.scalar(subject) is not None

    assert exists()
    assert client.post("/api/admin/undo").status_code == 204
    assert not exists() and db.get(Group, made["id"]) is None
    assert client.post("/api/admin/redo").status_code == 204
    assert exists() and slots(db) == [(1, 8), (1, 9)]

    assert client.post(f"/api/admin/logs/{log['id']}/revert").status_code == 204
    assert slots(db) == [] and db.get(Group, made["id"]) is None


def test_permissions(teacher_client: TestClient, school: SimpleNamespace) -> None:
    assert teacher_client.post(COURSES, json=course(school)).status_code == 403


# ---------- 조회 ----------
@pytest.fixture
def visitor(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """강좌는 관리자로 등록하고 조회는 비로그인으로 한다."""
    monkeypatch.setattr(targets, "limit_anonymous", lambda *_: None)
    monkeypatch.setattr(timetable, "limit_anonymous", lambda *_: None)
    monkeypatch.setattr(timetable, "get_viewer", lambda _: None)
    monkeypatch.setitem(app.dependency_overrides, get_viewer, lambda: None)
    return client


def test_course_list(visitor: TestClient, school: SimpleNamespace) -> None:
    robot = session(teacher_ids=[school.t1.id], room_id=school.room.id)
    create(visitor, course(school, "로봇 제작", robot, session(weekday=3, block=2), grade=1))
    create(visitor, course(school, "제빵", session(effective_from="2099-05-01")))

    [only] = visitor.get(COURSES, params={"week": str(MON)}).json()
    assert (only["name"], only["grade"]) == ("로봇 제작", 1)
    first = only["sessions"][0]
    assert (first["weekday"], first["block"]) == (1, 1)
    assert [t["name"] for t in first["teachers"]] == ["김○생"]
    assert first["room"]["name"] == "테스트실"
    both = visitor.get(COURSES, params={"term_id": school.term.id}).json()
    assert [c["name"] for c in both] == ["로봇 제작", "제빵"]
    assert visitor.get(COURSES, params={"week": "2099-03-10"}).status_code == 422
    # 강좌는 반을 고르는 목록에 나오지 않는다
    assert {g["type"] for g in visitor.get("/api/groups").json()} == {"class"}
    numbers = [p["number"] for p in visitor.get("/api/periods", params={"date": str(MON)}).json()]
    assert numbers == list(range(1, 12))


def test_course_starting_midweek(visitor: TestClient, school: SimpleNamespace) -> None:
    """수요일에 시작하면 그 주 월요일 시간은 아직 없다."""
    span = {"effective_from": "2099-03-11"}
    create(visitor, course(school, "제빵", session(**span), session(weekday=4, **span)))
    [only] = visitor.get(COURSES, params={"week": str(MON)}).json()
    assert [s["weekday"] for s in only["sessions"]] == [4]


def test_custom_timetable(visitor: TestClient, school: SimpleNamespace, db: Session) -> None:
    add_slot(db, school, 1, [school.g1], [school.t2])
    add_slot(db, school, 1, [school.g2], [])
    robot = create(visitor, course(school, "로봇 제작", session(teacher_ids=[school.t1.id])))
    create(visitor, course(school, "코딩", session()))
    cancel = {"date": str(MON), "block": 1, "group_id": robot["id"], "type": "cancel"}

    def cells(*groups: int) -> list[tuple]:
        res = visitor.get("/api/timetable/custom", params={"groups": groups, "week": str(MON)})
        assert res.status_code == 200, res.text
        return [
            (c["period_number"], c["group"]["name"], c["teachers"][0]["name"])
            for c in res.json()["days"][0]["cells"]
        ]

    mine = [(1, "테스트 1반", "이○생"), (8, "로봇 제작", "김○생"), (9, "로봇 제작", "김○생")]
    assert cells(school.g1.id, robot["id"]) == mine
    assert cells(school.g1.id, 2147483) == mine[:1]  # 지워진 강좌는 건너뛴다
    # 교사별 시간표에도 방과후가 나온다
    url = f"/api/timetable/teachers/{school.t1.id}"
    days = visitor.get(url, params={"week": str(MON)}).json()["days"]
    assert [c["period_number"] for c in days[0]["cells"]] == [8, 9]
    assert visitor.post(CHANGES, json=cancel).status_code == 201
    assert cells(school.g1.id, robot["id"]) == mine  # 휴강 칸도 남는다
    assert visitor.get("/api/timetable/custom").status_code == 422
