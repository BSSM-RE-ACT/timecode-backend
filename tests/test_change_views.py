"""변경 목록(since)·경고 목록·시간표 비교 API."""

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.api.deps import get_viewer
from app.core import rate_limit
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


# ---------- /changes?groups= ----------
def test_changes_for_groups(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    """걸리는 변경만: 전교, 그 반, 소속 반, 그 반을 그 시간에 맡은 교사."""
    major = Group(code="T-A", type=GroupType.major, grade=1, name="T-A")
    db.add(major)
    db.flush()
    db.add(GroupParent(group_id=major.id, parent_group_id=slots.g1.id))
    db.commit()
    everyone = post(client, type="cancel", period=7)
    g1 = post(client, type="cancel", group_id=slots.g1.id)
    g2 = post(client, type="cancel", group_id=slots.g2.id)
    t1 = post(client, type="cancel", period=None, teacher_id=slots.t1.id)
    t2 = post(client, type="cancel", period=1, teacher_id=slots.t2.id)
    post(client, type="cancel", period=2, teacher_id=slots.t2.id)  # 2교시에는 수업이 없다
    tuesday = {**change("cancel", None, teacher_id=slots.t1.id), "date": "2099-03-10"}
    assert client.post(URL, json=tuesday).status_code == 201

    def ids(groups: str) -> set[int]:
        res = client.get(URL, params={"date_from": str(MON), "groups": groups})
        assert res.status_code == 200, res.text
        return {c["id"] for c in res.json()}

    assert ids(f"{slots.g1.id}") == {everyone, g1, t1}
    assert ids(f"{slots.g2.id}") == {everyone, g2, t2}
    assert ids(f"{major.id}") == {everyone, g1}
    # 2반 5교시를 이선생 대신 김선생이 맡게 되면, 김선생의 변경은 2반에도 걸린다
    sub = {"subject_id": slots.math.id, "new_teacher_id": slots.t1.id}
    moved = post(client, type="substitute", period=5, group_id=slots.g2.id, **sub)
    assert ids(f"{slots.g2.id}") == {everyone, g2, t2, t1, moved}
    assert client.delete(f"{URL}/{moved}").status_code == 204
    assert ids(f"{slots.g1.id},{slots.g2.id}") == {everyone, g1, g2, t1, t2}
    for bad in ("", "a", "1,", "1;2", ",".join(["1"] * 51)):
        assert client.get(URL, params={"groups": bad}).status_code == 422


# ---------- /timetable/compare/pair ----------
@pytest.fixture
def no_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rate_limit.redis_client, "eval", lambda *_: (1, 60_000))


def pair(client: TestClient, **params: object) -> dict[str, Any]:
    res = client.get(f"{COMPARE}/pair", params=params)  # type: ignore[arg-type]
    assert res.status_code == 200, res.text
    return res.json()


def places(body: dict[str, Any]) -> list[tuple[int, int]]:
    return [(d["weekday"], d["period_number"]) for d in body["different"]]


def test_pair_two_groups(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    add_slot(db, slots, 3, [slots.g1], [slots.t1])
    add_slot(db, slots, 3, [slots.g2], [slots.t1], room=slots.room)  # 교실만 다르다
    body = pair(client, target="groups", left_id=slots.g1.id, right_id=slots.g2.id, left_week=MON)
    assert body["left"]["start_date"] == body["right"]["start_date"] == str(MON)
    assert [c["period_number"] for c in body["left"]["days"][0]["cells"]] == [1, 2, 3]
    assert [c["period_number"] for c in body["right"]["days"][0]["cells"]] == [1, 3]
    assert places(body) == [(1, 1), (1, 2)]


def test_pair_two_weeks(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    post(client, type="cancel", group_id=slots.g1.id)
    post(client, type="room", period=2, group_id=slots.g1.id, room_id=slots.room.id)
    week = {"left_week": MON, "right_week": MON + dt.timedelta(days=7)}
    body = pair(client, target="groups", left_id=slots.g1.id, **week)
    assert body["right"]["start_date"] == "2099-03-16"
    assert places(body) == [(1, 1), (1, 2)]
    assert places(pair(client, target="groups", left_id=slots.g2.id, **week)) == []


def test_pair_two_teachers(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    ids = {"left_id": slots.t1.id, "right_id": slots.t2.id}
    assert places(pair(client, target="teachers", left_week=MON, **ids)) == [(1, 1), (1, 2)]


@pytest.mark.usefixtures("no_limit")
def test_pair_anonymous(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    app.dependency_overrides.pop(get_viewer)
    params = {"target": "groups", "left_id": slots.g1.id, "left_week": MON}
    body = pair(client, right_id=slots.g2.id, **params)
    names = [t["name"] for t in body["left"]["days"][0]["cells"][0]["teachers"]]
    assert names == ["김○생"]
    for bad, status in (
        ({}, 422),  # 같은 것끼리
        ({"right_id": 999_999_999}, 404),
        ({"right_week": "2099-03-10"}, 422),
    ):
        res = client.get(f"{COMPARE}/pair", params={**params, **bad})  # type: ignore[arg-type]
        assert res.status_code == status


# ---------- 시간표 조회의 휴강 칸 ----------
def test_read_shows_cancelled_but_not_moved(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    """휴강은 칸으로 내려주고, 빈 칸으로 옮겨서 비게 된 자리는 내려주지 않는다."""
    post(client, type="cancel", group_id=slots.g1.id)
    cell = {"date": str(MON), "group_id": slots.g1.id}
    res = client.post(
        f"{URL}/swap",
        json={"source": {**cell, "period_number": 2}, "target": {**cell, "period_number": 4}},
    )
    assert res.status_code == 201, res.text

    def cells(path: str) -> list[tuple[int, str]]:
        days = client.get(f"/api/timetable/{path}", params={"date": str(MON)}).json()["days"]
        return [(c["period_number"], c["status"]) for c in days[0]["cells"]]

    expected = [(1, "cancelled"), (4, "changed")]
    assert cells(f"groups/{slots.g1.id}") == expected
    assert cells(f"teachers/{slots.t1.id}") == expected
    # 옮긴 뒤 그날 전체가 휴강이어도 옮기기 전 자리는 나오지 않는다
    post(client, type="cancel", period=None)
    assert cells(f"groups/{slots.g1.id}") == [(1, "cancelled"), (4, "cancelled")]


@pytest.mark.parametrize(
    "path",
    [
        "/api/changes",
        "/api/changes/deleted?since=2099-04-01T00:00:00",
        "/api/changes/1",
        "/api/base-slots",
        "/api/base-slots/1",
        "/api/timetable/compare?date_from=2099-04-06",
    ],
)
def test_anonymous_limit(client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    """비로그인 조회만 요청 수를 제한한다."""
    over = rate_limit.get_settings().rate_limit_ip_per_min + 1
    monkeypatch.setattr(rate_limit.redis_client, "eval", lambda *_: (over, 60_000))
    assert client.get(path).status_code in (200, 404)
    monkeypatch.setitem(app.dependency_overrides, get_viewer, lambda: None)
    assert client.get(path).status_code == 429
