"""3단 보기·드래그 교체·시수 통계."""

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models.tables import (
    Change,
    ChangeLog,
    DaySchedule,
    Holiday,
    Period,
    PeriodSet,
    Room,
    SlotLock,
    SlotTeacher,
    Teacher,
)
from tests.test_conflicts import MON, URL, add_slot, change, codes, slots  # noqa: F401

BOARD = "/api/timetable/board"
HOURS = "/api/stats/hours"
SWAP = f"{URL}/swap"
DAY = {"date_from": str(MON), "date_to": str(MON)}


@pytest.fixture
def s(slots: SimpleNamespace, db: Session) -> SimpleNamespace:  # noqa: F811
    """월 1교시: 1반 수학(김) / 2반 국어(이). 월 2교시: 1반 수학(김). 두 반 다 홈교실 있음."""
    slots.h1, slots.h2 = Room(name="홈1"), Room(name="홈2")
    db.add_all([slots.h1, slots.h2])
    db.flush()
    slots.g1.home_room_id, slots.g2.home_room_id = slots.h1.id, slots.h2.id
    db.commit()
    return slots


def cells(client: TestClient, day: dt.date = MON) -> dict[tuple[int, int], Any]:
    week = day - dt.timedelta(days=day.weekday())
    days = client.get(BOARD, params={"week": str(week)}).json()["days"]
    return {(c["period_number"], c["group_id"]): c for c in days[day.weekday()]["cells"]}


def lesson(c: Any) -> tuple[int, list[int], int]:
    return c["subject_id"], c["teacher_ids"], c["room_id"]


def swap(client: TestClient, a: tuple[Any, int], b: tuple[Any, int], day: dt.date = MON) -> Any:
    def ref(cell: tuple[Any, int], d: dt.date) -> dict[str, object]:
        return {"date": str(d), "period_number": cell[1], "group_id": cell[0].id}

    return client.post(SWAP, json={"source": ref(a, MON), "target": ref(b, day)})


def ok(res: Any) -> Any:
    assert res.status_code == 201, res.text
    return res.json()


# ---------- 3단 보기 ----------
def test_board(client: TestClient, s: SimpleNamespace, db: Session) -> None:
    ok(client.post(URL, json=change("cancel", 1, group_id=s.g2.id, memo="출장")))
    db.add(SlotLock(period_number=2, group_id=s.g1.id, created_by=s.admin.id))
    db.add(Holiday(date=MON + dt.timedelta(days=1), name="휴일"))
    db.commit()
    body = client.get(BOARD, params={"week": str(MON)}).json()
    assert [d["date"] for d in body["days"]] == [str(MON + dt.timedelta(days=i)) for i in range(5)]
    assert [d["day_off"] for d in body["days"]] == [False, True, False, False, False]
    assert {t["name"] for t in body["teachers"]} >= {"김선생", "이선생"}
    assert {r["name"] for r in body["rooms"]} >= {"홈1", "홈2"}

    c = cells(client)
    math = (s.math.id, [s.t1.id], s.h1.id)
    assert lesson(c[(1, s.g1.id)]) == math
    assert (c[(1, s.g1.id)]["status"], c[(1, s.g1.id)]["locked"]) == ("normal", False)
    assert c[(2, s.g1.id)]["locked"] is True
    off = c[(1, s.g2.id)]
    assert (off["status"], off["memo"]) == ("cancelled", "출장")
    assert lesson(off) == lesson(off["base"]) == (s.korean.id, [s.t2.id], s.h2.id)


def test_board_params(client: TestClient) -> None:
    assert client.get(BOARD).status_code == 200
    assert client.get(BOARD, params={"week": "2099-03-10"}).status_code == 422


@pytest.mark.parametrize("url", [BOARD, HOURS])
def test_admin_only(teacher_client: TestClient, url: str) -> None:
    assert teacher_client.get(url).status_code == 403


# ---------- 드래그 교체 ----------
def test_swap_between_groups(client: TestClient, s: SimpleNamespace, db: Session) -> None:
    """같은 교시 두 반의 수업을 맞바꾼다. 홈교실 수업은 옮긴 반의 홈교실에서 한다."""
    body = ok(swap(client, (s.g1, 1), (s.g2, 1)))
    a, b = body["changes"]
    assert a["swap_pair_id"] == b["swap_pair_id"] is not None
    assert body["warnings"] == []
    c = cells(client)
    assert lesson(c[(1, s.g1.id)]) == (s.korean.id, [s.t2.id], s.h1.id)
    assert lesson(c[(1, s.g2.id)]) == (s.math.id, [s.t1.id], s.h2.id)
    # 다시 바꾸면 원래 내용으로 돌아온다
    ok(swap(client, (s.g1, 1), (s.g2, 1)))
    assert lesson(cells(client)[(1, s.g1.id)]) == (s.math.id, [s.t1.id], s.h1.id)
    assert db.scalar(select(func.count()).select_from(ChangeLog)) == 4


def test_swap_periods_carries_special_room(
    client: TestClient, s: SimpleNamespace, db: Session
) -> None:
    add_slot(db, s, 3, [s.g1], [s.t2], s.room, subject=s.korean)
    ok(swap(client, (s.g1, 2), (s.g1, 3)))
    c = cells(client)
    assert lesson(c[(2, s.g1.id)]) == (s.korean.id, [s.t2.id], s.room.id)
    assert lesson(c[(3, s.g1.id)]) == (s.math.id, [s.t1.id], s.h1.id)


def test_move_to_empty_cell_other_day(client: TestClient, s: SimpleNamespace) -> None:
    tue = MON + dt.timedelta(days=1)
    body = ok(swap(client, (s.g1, 1), (s.g1, 5), tue))
    assert body["warnings"] == []
    assert cells(client)[(1, s.g1.id)]["status"] == "cancelled"
    assert lesson(cells(client, tue)[(5, s.g1.id)]) == (s.math.id, [s.t1.id], s.h1.id)
    # 한 건을 지우면 짝도 지워져 원래대로
    assert client.delete(f"{URL}/{body['changes'][1]['id']}").status_code == 204
    assert cells(client)[(1, s.g1.id)]["status"] == "normal"
    assert cells(client, tue) == {}


def test_move_into_cancelled_cell(client: TestClient, s: SimpleNamespace) -> None:
    ok(client.post(URL, json=change("cancel", 1, group_id=s.g1.id)))
    ok(swap(client, (s.g1, 2), (s.g1, 1)))
    c = cells(client)
    assert (c[(1, s.g1.id)]["status"], c[(2, s.g1.id)]["status"]) == ("changed", "cancelled")


def test_swap_team_teaching(client: TestClient, s: SimpleNamespace, db: Session) -> None:
    """두 교사가 함께 가르치는 수업은 두 사람이 같이 옮겨 간다."""
    helper = Teacher(name="함께샘")
    db.add(helper)
    db.commit()
    add_slot(db, s, 3, [s.g1], [s.t2, helper], subject=s.korean)
    both = sorted([s.t2.id, helper.id])
    found = client.get(
        f"{URL}/swap-candidates",
        params={"date": str(MON), "period_number": 3, "group_id": s.g1.id},
    )
    assert found.status_code == 200, found.text
    body = ok(swap(client, (s.g1, 2), (s.g1, 3)))
    c = cells(client)
    assert lesson(c[(2, s.g1.id)]) == (s.korean.id, both, s.h1.id)
    assert lesson(c[(3, s.g1.id)]) == (s.math.id, [s.t1.id], s.h1.id)
    # 함께 옮겨 간 교사도 그 시간에 다른 수업을 맡을 수 없다
    cover = {"group_id": s.g1.id, "teacher_id": s.t1.id, "new_teacher_id": helper.id}
    ok(client.post(URL, json=change("substitute", 1, **cover)))
    away = change("cancel", None, teacher_id=helper.id)
    ok(client.post(URL, json=away))
    assert cells(client)[(2, s.g1.id)]["status"] == "cancelled"
    # 되돌리면 두 교사 그대로 원래 자리로
    assert client.delete(f"{URL}/{body['changes'][0]['id']}").status_code == 204
    assert cells(client)[(3, s.g1.id)]["status"] == "cancelled"


def test_team_swap_conflict_and_teacher_checks(
    client: TestClient, s: SimpleNamespace, db: Session
) -> None:
    helper = Teacher(name="함께샘")
    db.add(helper)
    db.commit()
    add_slot(db, s, 3, [s.g1], [s.t2, helper], subject=s.korean)
    add_slot(db, s, 2, [s.g2], [helper])
    # 함께 가르치는 교사 한 명만 겹쳐도 막는다
    assert "teacher_double" in codes(swap(client, (s.g1, 2), (s.g1, 3)))
    base = change("swap", 5, group_id=s.g1.id, subject_id=s.math.id)
    assert client.post(URL, json=base | {"co_teacher_ids": [helper.id]}).status_code == 422
    unknown = base | {"new_teacher_id": s.t1.id, "co_teacher_ids": [10**8]}
    assert client.post(URL, json=unknown).status_code == 404
    spare = Teacher(name="여유샘")
    db.add(spare)
    db.commit()
    ok(client.post(URL, json=base | {"new_teacher_id": s.t1.id, "co_teacher_ids": [spare.id]}))
    res = client.delete(f"/api/admin/teachers/{spare.id}", params={"version": 1})
    assert res.status_code == 409, res.text


def test_swap_conflicts(client: TestClient, s: SimpleNamespace, db: Session) -> None:
    # 2교시 수학(김)을 2반 1교시로 → 김선생은 1교시에 1반 수업 중
    assert "teacher_double" in codes(swap(client, (s.g1, 2), (s.g2, 1)))
    db.add(SlotLock(period_number=1, group_id=s.g2.id, created_by=s.admin.id))
    db.commit()
    assert "slot_locked" in codes(swap(client, (s.g1, 1), (s.g2, 1)))
    assert db.scalar(select(func.count()).select_from(Change)) == 0


def test_swap_rejected(client: TestClient, s: SimpleNamespace, db: Session) -> None:
    def rejected(*args: Any) -> str:
        res = swap(client, *args)
        assert res.status_code == 422, res.text
        return res.json()["detail"]

    assert "같은 칸" in rejected((s.g1, 1), (s.g1, 1))
    assert "옮길 수업이 없습니다" in rejected((s.g1, 5), (s.g1, 1))
    tue, wed = MON + dt.timedelta(days=1), MON + dt.timedelta(days=2)
    db.add(Holiday(date=tue, name="휴일"))
    short = PeriodSet(term_id=s.term.id, name="단축")
    db.add(short)
    db.flush()
    times = {"start_time": dt.time(9), "end_time": dt.time(9, 30)}
    db.add(Period(period_set_id=short.id, number=1, **times))
    db.add(DaySchedule(date=wed, period_set_id=short.id))
    db.commit()
    assert "공휴일" in rejected((s.g1, 1), (s.g1, 1), tue)
    assert "교시표" in rejected((s.g1, 1), (s.g1, 2), wed)
    ok(client.post(URL, json=change("event", 2, group_id=s.g1.id)))
    assert "행사" in rejected((s.g1, 1), (s.g1, 2))
    # 누가 가르치는지 모르는 수업은 옮길 수 없다
    db.execute(delete(SlotTeacher).where(SlotTeacher.teacher_id == s.t2.id))
    db.commit()
    assert "교사가 정해진" in rejected((s.g2, 1), (s.g2, 6))


def test_swap_blocked_by_stronger_change(
    client: TestClient, s: SimpleNamespace, db: Session
) -> None:
    """전교 휴강(all > group)인 교시로는 옮겨도 수업이 되지 않으니 막는다."""
    ok(client.post(URL, json=change("cancel", 5)))
    res = swap(client, (s.g1, 1), (s.g1, 5))
    assert res.status_code == 409
    assert "우선순위" in res.json()["detail"]
    assert db.scalar(select(func.count()).select_from(Change)) == 1


def test_swap_permission(teacher_client: TestClient, s: SimpleNamespace) -> None:
    assert swap(teacher_client, (s.g1, 1), (s.g2, 1)).status_code == 403


# ---------- 시수 통계 ----------
def hours(client: TestClient, **params: str) -> dict[str, tuple[int, ...]]:
    res = client.get(HOURS, params=params or DAY)
    assert res.status_code == 200, res.text
    keys = ("base", "actual", "substituted", "covered", "cancelled")
    return {t["name"]: tuple(t[k] for k in keys) for t in res.json()["teachers"]}


def test_hours(client: TestClient, s: SimpleNamespace, db: Session) -> None:
    h = hours(client)
    assert (h["김선생"], h["이선생"]) == ((2, 2, 0, 0, 0), (1, 1, 0, 0, 0))
    ok(client.post(URL, json=change("substitute", 2, group_id=s.g1.id, new_teacher_id=s.t2.id)))
    ok(client.post(URL, json=change("cancel", 1, group_id=s.g1.id)))
    h = hours(client)
    assert (h["김선생"], h["이선생"]) == ((2, 0, 0, 1, 1), (1, 2, 1, 0, 0))
    # 다음 주까지 보면 기본 시수가 두 배
    two_weeks = hours(client, date_from=str(MON), date_to=str(MON + dt.timedelta(days=7)))
    assert two_weeks["김선생"] == (4, 2, 0, 1, 1)
    # 학기 전체(200일)까지
    far = str(MON + dt.timedelta(days=200))
    assert client.get(HOURS, params={"date_from": str(MON), "date_to": far}).status_code == 422


def test_hours_swap_is_not_makeup(client: TestClient, s: SimpleNamespace) -> None:
    ok(swap(client, (s.g1, 1), (s.g2, 1)))
    h = hours(client)
    assert (h["김선생"], h["이선생"]) == ((2, 2, 0, 0, 0), (1, 1, 0, 0, 0))


def test_hours_move_is_not_cancel(client: TestClient, s: SimpleNamespace) -> None:
    """빈 칸으로 옮긴 수업은 휴강으로 세지 않는다."""
    ok(swap(client, (s.g1, 1), (s.g1, 5)))
    assert hours(client)["김선생"] == (2, 2, 0, 0, 0)


def test_hours_after_swap(client: TestClient, s: SimpleNamespace, db: Session) -> None:
    """교체한 뒤의 보강·휴강은 교체로 그 칸을 맡게 된 교사 것으로 센다."""
    t3 = Teacher(name="박선생")
    db.add(t3)
    db.commit()
    ok(swap(client, (s.g1, 1), (s.g2, 1)))  # 1반은 이선생, 2반은 김선생
    ok(client.post(URL, json=change("substitute", 1, group_id=s.g1.id, new_teacher_id=t3.id)))
    ok(client.post(URL, json=change("cancel", 1, group_id=s.g2.id)))
    h = hours(client)
    assert h["박선생"] == (0, 1, 1, 0, 0)
    assert h["이선생"] == (1, 0, 0, 1, 0)
    assert h["김선생"] == (2, 1, 0, 0, 1)


def test_hours_combined_class_counts_once(
    client: TestClient, s: SimpleNamespace, db: Session
) -> None:
    add_slot(db, s, 4, [s.g1, s.g2], [s.t2], s.room)
    assert hours(client)["이선생"] == (2, 2, 0, 0, 0)
    # 한 반만 휴강이면 교사는 여전히 수업한다
    ok(client.post(URL, json=change("cancel", 4, group_id=s.g1.id)))
    assert hours(client)["이선생"] == (2, 2, 0, 0, 0)
