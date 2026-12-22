"""변경 목록(since)·경고 목록·시간표 비교 API."""

import datetime as dt
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.api.deps import get_viewer
from app.main import app
from app.models.tables import (
    Change,
    ChangeLog,
    DaySchedule,
    Group,
    GroupParent,
    GroupType,
    Holiday,
    Period,
    PeriodSet,
    SlotLock,
)
from tests.test_conflicts import MON, URL, add_slot, change, slots  # noqa: F401

COMPARE = "/api/timetable/compare"
WARN = "/api/warnings"
WEEK = {"date_from": str(MON), "date_to": str(MON + dt.timedelta(days=6))}


def post(client: TestClient, **kw: object) -> int:
    res = client.post(URL, json=change(**kw))  # type: ignore[arg-type]
    assert res.status_code == 201, res.text
    return res.json()["id"]


# ---------- /changes?since= ----------
def test_since(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    old = post(client, type="cancel", group_id=slots.g1.id)
    new = post(client, type="cancel", group_id=slots.g2.id)
    for id_, hour in ((old, 9), (new, 10)):
        at = dt.datetime(2026, 12, 1, hour, tzinfo=dt.timezone(dt.timedelta(hours=9)))
        db.execute(update(Change).where(Change.id == id_).values(updated_at=at))
    db.commit()

    def since(value: str, **kw: object) -> list[int]:
        res = client.get(URL, params={"since": value, "date_from": str(MON), **kw})
        assert res.status_code == 200, res.text
        return [c["id"] for c in res.json()]

    assert since("2026-12-01T09:00:00+09:00") == [old, new]  # 경계 포함
    assert since("2026-12-01T09:00:01+09:00") == [new]
    assert since("2026-12-01T09:30:00") == [new]  # 시간대 없으면 한국 시간
    assert since("2026-12-01T00:30:00Z") == [new]
    assert since("2026-12-01T10:00:01+09:00") == []
    assert since("2026-12-01", group_id=slots.g1.id) == [old]  # 다른 조건과 함께
    # 수정하면 다시 나온다
    client.patch(f"{URL}/{old}", json={"version": 1, "memo": "수정"})
    assert since("2026-12-01T09:30:00") == [old, new]
    assert client.get(URL, params={"since": "어제"}).status_code == 422


def test_deleted(anon: TestClient, client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    old, new, kept = (
        post(client, type="cancel", period=p, group_id=slots.g1.id) for p in (1, 2, 3)
    )
    for id_, hour in ((old, 9), (new, 10)):
        assert client.delete(f"{URL}/{id_}").status_code == 204
        at = dt.datetime(2026, 12, 1, hour, tzinfo=dt.timezone(dt.timedelta(hours=9)))
        log = ChangeLog.entity_id == id_, ChangeLog.action == "delete"
        db.execute(update(ChangeLog).where(*log).values(created_at=at))
    db.commit()

    def deleted(since: str) -> list[int]:
        res = client.get(f"{URL}/deleted", params={"since": since})
        assert res.status_code == 200, res.text
        return [c["id"] for c in res.json()]

    assert deleted("2026-12-01T09:00:00") == [old, new]  # 경계 포함, 한국 시간
    assert deleted("2026-12-01T00:30:00Z") == [new]
    assert deleted("2026-12-01T10:00:01") == []
    assert kept not in deleted("2026-01-01")
    assert client.get(f"{URL}/deleted").status_code == 422
    # 같은 id로 되살아나면 삭제 목록에서 빠진다
    db.add(Change(id=old, date=MON, scope="all", type="cancel", created_by=slots.admin.id))
    db.commit()
    assert deleted("2026-12-01T09:00:00") == [new]


def test_deleted_swap_pair(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    pair = [
        change("swap", group_id=slots.g1.id, new_teacher_id=slots.t2.id),
        change("swap", group_id=slots.g2.id, new_teacher_id=slots.t1.id),
    ]
    ids = [c["id"] for c in client.post(f"{URL}/batch", json={"changes": pair}).json()["changes"]]
    client.delete(f"{URL}/{ids[0]}")
    res = client.get(f"{URL}/deleted", params={"since": "2026-01-01"}).json()
    assert [c["id"] for c in res] == ids


# ---------- /warnings ----------
def test_warnings(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    assert client.get(WARN, params=WEEK).json() == []
    no_effect = post(client, type="cancel", period=7, group_id=slots.g1.id)
    cancel = post(client, type="cancel", period=2, group_id=slots.g1.id)
    # 등록한 뒤에 생긴 문제도 잡는다: 칸 고정, 기본 시간표 겹침
    db.add(SlotLock(period_number=2, date=MON, created_by=slots.admin.id))
    g3 = Group(code="T-3", type=GroupType.class_, grade=1, name="테스트 3반")
    db.add(g3)
    db.commit()
    add_slot(db, slots, 1, [g3], [slots.t1], subject=slots.korean)

    res = client.get(WARN, params=WEEK).json()
    assert [(w["period_number"], w["code"], w["severity"], w["change_ids"]) for w in res] == [
        (1, "teacher_double", "error", []),
        (2, "slot_locked", "error", [cancel]),
        (7, "no_effect", "warning", [no_effect]),
    ]
    assert "김선생" in res[0]["message"]
    # 기본 시간표 겹침은 매주 반복되고, 나머지는 그날만
    next_week = {"date_from": str(MON + dt.timedelta(days=7))}
    assert [w["code"] for w in client.get(WARN, params=next_week).json()] == ["teacher_double"]


def test_warnings_permission(anon: TestClient, seed: SimpleNamespace) -> None:
    assert anon.get(WARN).status_code == 401


def test_warnings_forbidden_for_teacher(teacher_client: TestClient) -> None:
    assert teacher_client.get(WARN).status_code == 403


# ---------- /timetable/compare ----------
def test_compare(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    slots.g1.home_room_id = slots.room.id
    db.commit()
    assert client.get(COMPARE, params=WEEK).json() == []
    cancel = post(client, type="cancel", group_id=slots.g2.id, memo="출장")
    sub = post(client, type="substitute", period=2, group_id=slots.g1.id,
               new_teacher_id=slots.t2.id)  # fmt: skip
    added = post(client, type="substitute", period=5, group_id=slots.g1.id,
                 subject_id=slots.korean.id, new_teacher_id=slots.t1.id)  # fmt: skip

    math = {"subject_id": slots.math.id, "room_id": slots.room.id}
    korean = {"subject_id": slots.korean.id}
    t1, t2 = [slots.t1.id], [slots.t2.id]
    assert client.get(COMPARE, params=WEEK).json() == [
        {"date": str(MON), "period_number": 1, "group_id": slots.g2.id, "status": "cancelled",
         "before": {**korean, "room_id": None, "teacher_ids": t2}, "after": None,
         "change_ids": [cancel], "memo": "출장"},
        {"date": str(MON), "period_number": 2, "group_id": slots.g1.id, "status": "changed",
         "before": {**math, "teacher_ids": t1}, "after": {**math, "teacher_ids": t2},
         "change_ids": [sub], "memo": None},
        {"date": str(MON), "period_number": 5, "group_id": slots.g1.id, "status": "changed",
         "before": None, "after": {**korean, "room_id": slots.room.id, "teacher_ids": t1},
         "change_ids": [added], "memo": None},
    ]  # fmt: skip

    def periods(**kw: object) -> list[int]:
        return [d["period_number"] for d in client.get(COMPARE, params={**WEEK, **kw}).json()]

    assert periods(group_id=slots.g1.id) == [2, 5]
    assert periods(teacher_id=slots.t1.id) == [2, 5]  # 2교시는 빠지고 5교시는 새로 맡음
    assert periods(teacher_id=slots.t2.id) == [1, 2]

    db.add(Holiday(date=MON, name="휴일"))
    db.commit()
    assert periods() == []


def test_compare_same_value_is_not_diff(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    post(client, type="substitute", group_id=slots.g1.id, new_teacher_id=slots.t1.id)
    assert client.get(COMPARE, params=WEEK).json() == []


def test_compare_includes_split_groups(
    client: TestClient, seed: SimpleNamespace, db: Session
) -> None:
    major = Group(code="T-A", type=GroupType.major, grade=1, name="T-A")
    db.add(major)
    db.flush()
    db.add(GroupParent(group_id=major.id, parent_group_id=seed.g1.id))
    db.commit()
    add_slot(db, seed, 3, [major], [seed.t1])
    post(client, type="cancel", period=3, group_id=seed.g1.id)
    res = client.get(COMPARE, params={**WEEK, "group_id": seed.g1.id}).json()
    assert [d["group_id"] for d in res] == [major.id]


@pytest.mark.parametrize(
    ("params", "status"),
    [
        ({}, 200),
        ({"date_from": "2099-03-09"}, 200),
        ({"date_from": "2099-03-09", "date_to": "2099-03-08"}, 422),
        ({"date_from": "2099-03-01", "date_to": "2099-05-01"}, 200),  # 62일
        ({"date_from": "2099-03-01", "date_to": "2099-05-02"}, 422),
        ({"date_from": "9999-12-31"}, 422),
    ],
)
def test_date_range(anon: TestClient, params: dict[str, str], status: int) -> None:
    assert anon.get(COMPARE, params=params).status_code == status


def test_period_not_in_day_schedule(
    client: TestClient,
    slots: SimpleNamespace,  # noqa: F811
    db: Session,
) -> None:
    """단축수업 날 교시표에 없는 교시는 수업이 없는 것으로 본다."""
    short = PeriodSet(term_id=slots.term.id, name="단축")
    db.add(short)
    db.flush()
    times = {"start_time": dt.time(9), "end_time": dt.time(9, 30)}
    db.add(Period(period_set_id=short.id, number=1, **times))
    db.add(DaySchedule(date=MON, period_set_id=short.id))
    db.commit()
    post(client, type="cancel", period=1, group_id=slots.g1.id)
    ignored = post(client, type="cancel", period=2, group_id=slots.g1.id)
    diffs = client.get(COMPARE, params=WEEK).json()
    assert [d["period_number"] for d in diffs] == [1]
    warned = client.get(WARN, params=WEEK).json()
    assert [(w["code"], w["change_ids"]) for w in warned] == [("no_effect", [ignored])]


# ---------- 비로그인 memo ----------
def test_memo_hidden_from_anonymous(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    id_ = post(client, type="cancel", group_id=slots.g1.id, memo="김선생 출장")

    def memos() -> list[str | None]:
        return [
            client.get(URL, params={"date_from": str(MON)}).json()[0]["memo"],
            client.get(f"{URL}/{id_}").json()["memo"],
            client.get(COMPARE, params=WEEK).json()[0]["memo"],
        ]

    assert memos() == ["김선생 출장"] * 3
    app.dependency_overrides.pop(get_viewer)  # 로그아웃
    assert memos() == [None] * 3
