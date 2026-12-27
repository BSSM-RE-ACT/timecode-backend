"""공강 교사·빈 특별실."""

import datetime as dt
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.tables import DaySchedule, Holiday, Period, PeriodSet, Room
from tests.test_conflicts import MON, URL, add_slot, change, slots  # noqa: F401

TEACHERS = "/api/free/teachers"
ROOMS = "/api/free/rooms"
DAY = {"date": str(MON)}


def free(client: TestClient, url: str, period: int) -> list[str]:
    """시드에 있는 것만 추려 이름으로."""
    res = client.get(url, params={**DAY, "period_number": period})
    assert res.status_code == 200, res.text
    [only] = res.json()["periods"]
    assert only["period_number"] == period
    names = [x["name"] for x in only[url.rsplit("/", 1)[1]]]
    return [n for n in names if n in ("김선생", "이선생", "음악실", "테스트실")]


def test_free_teachers(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    """1교시 김·이 수업, 2교시 김 수업."""
    assert free(client, TEACHERS, 1) == []
    assert free(client, TEACHERS, 2) == ["이선생"]
    assert free(client, TEACHERS, 3) == ["이선생", "김선생"]  # 그날 수업이 적은 순
    # 이선생이 2교시 보강을 맡으면 김선생이 빈다
    sub = change("substitute", 2, group_id=slots.g1.id, new_teacher_id=slots.t2.id)
    assert client.post(URL, json=sub).status_code == 201
    assert free(client, TEACHERS, 2) == ["김선생"]


def test_cancelled_class_vs_away_teacher(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    # 반 휴강이면 교사는 빈다
    client.post(URL, json=change("cancel", 1, group_id=slots.g1.id))
    assert free(client, TEACHERS, 1) == ["김선생"]
    # 교사 종일 휴강(출장)이면 수업이 없어도 공강이 아니다
    client.post(URL, json=change("cancel", None, teacher_id=slots.t1.id))
    assert free(client, TEACHERS, 1) == []
    assert free(client, TEACHERS, 5) == ["이선생"]


def test_free_rooms(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    music = Room(name="음악실", is_special=True)
    db.add(music)
    db.commit()
    add_slot(db, slots, 3, [slots.g2], [slots.t2], music)
    assert free(client, ROOMS, 1) == ["음악실"]  # 특별실이 아닌 테스트실은 안 나온다
    assert free(client, ROOMS, 3) == []
    client.post(URL, json=change("cancel", 3, group_id=slots.g2.id))
    assert free(client, ROOMS, 3) == ["음악실"]
    client.post(URL, json=change("room", 2, group_id=slots.g1.id, room_id=music.id))
    assert free(client, ROOMS, 2) == []


@pytest.mark.parametrize("url", [TEACHERS, ROOMS])
def test_periods_and_day_off(
    client: TestClient,
    slots: SimpleNamespace,  # noqa: F811
    db: Session,
    url: str,
) -> None:
    def numbers(day: dt.date) -> tuple[bool, list[int]]:
        body = client.get(url, params={"date": str(day)}).json()
        return body["day_off"], [p["period_number"] for p in body["periods"]]

    assert numbers(MON) == (False, [1, 2, 3, 4, 5, 6, 7])
    short = PeriodSet(term_id=slots.term.id, name="단축")
    db.add(short)
    db.flush()
    times = {"start_time": dt.time(9), "end_time": dt.time(9, 30)}
    db.add_all(Period(period_set_id=short.id, number=n, **times) for n in (1, 2))
    db.add(DaySchedule(date=MON, period_set_id=short.id))
    db.add(Holiday(date=MON + dt.timedelta(days=1), name="휴일"))
    db.commit()
    assert numbers(MON) == (False, [1, 2])
    assert numbers(MON + dt.timedelta(days=1)) == (True, [])
    assert client.get(url).status_code == 422
    assert client.get(url, params={**DAY, "period_number": 12}).status_code == 422


@pytest.mark.parametrize("url", [TEACHERS, ROOMS])
def test_permission(teacher_client: TestClient, url: str) -> None:
    """관리자가 아닌 교직원도 볼 수 있다."""
    assert teacher_client.get(url, params=DAY).status_code == 200


@pytest.mark.parametrize("url", [TEACHERS, ROOMS])
def test_anonymous_cannot_see(anon: TestClient, url: str) -> None:
    assert anon.get(url, params=DAY).status_code == 401
