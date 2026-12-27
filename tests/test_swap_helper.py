"""교체 도우미 — 바꿀 수 있는 칸 찾기, 연쇄 교체, 한꺼번에 저장."""

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.tables import (
    BaseSlot,
    Change,
    ChangeLog,
    Holiday,
    Room,
    SlotGroup,
    SlotLock,
    SlotTeacher,
    Teacher,
)
from tests.test_board import SWAP, cells
from tests.test_conflicts import MON, URL, add_slot, change, codes

FIND, BATCH = f"{URL}/swap-candidates", f"{URL}/swap-batch"
TUE = MON + dt.timedelta(days=1)
Spot = tuple[str, int]  # 날짜, 교시


@pytest.fixture
def s(seed: SimpleNamespace, db: Session) -> SimpleNamespace:
    """월요일만 수업이 있다. 1반: 1 수학(김) 2 국어(이) 3 영어(박) / 2반: 1 이 2 최 3 김."""
    seed.t3, seed.t4 = Teacher(name="박선생"), Teacher(name="최선생")
    seed.h1, seed.h2 = Room(name="홈1"), Room(name="홈2")
    db.add_all([seed.t3, seed.t4, seed.h1, seed.h2])
    db.flush()
    seed.g1.home_room_id, seed.g2.home_room_id = seed.h1.id, seed.h2.id
    db.commit()
    for period, teacher in enumerate((seed.t1, seed.t2, seed.t3), 1):
        subject = seed.korean if teacher is seed.t2 else seed.math
        add_slot(db, seed, period, [seed.g1], [teacher], subject=subject)
    for period, teacher in enumerate((seed.t2, seed.t4, seed.t1), 1):
        add_slot(db, seed, period, [seed.g2], [teacher])
    return seed


def find(
    client: TestClient, group_id: int, period: int, day: dt.date = MON, week: dt.date | None = None
) -> dict[str, Any]:
    params = {"date": str(day), "period_number": period, "group_id": group_id}
    if week:
        params["week"] = str(week)
    res = client.get(FIND, params=params)
    assert res.status_code == 200, res.text
    return res.json()


def at(ref: dict[str, Any]) -> Spot:
    return ref["date"], ref["period_number"]


def by_spot(body: dict[str, Any]) -> dict[Spot, dict[str, Any]]:
    return {at(t): t for t in body["targets"]}


def paths(body: dict[str, Any]) -> list[list[tuple[Spot, Spot]]]:
    return [[(at(x["source"]), at(x["target"])) for x in c["steps"]] for c in body["chains"]]


def n_changes(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(Change)) or 0


# ---------- 후보 찾기 ----------
def test_targets_in_another_week(client: TestClient, db: Session, s: SimpleNamespace) -> None:
    """다음 주를 보면 그 주의 칸만 나오고, 그날 교사 출장까지 본다. 나온 후보는 저장된다."""
    nxt = MON + dt.timedelta(days=7)
    away = change("cancel", 4, date=str(nxt), teacher_id=s.t1.id)
    assert client.post(URL, json=away).status_code == 201
    body = find(client, s.g1.id, 1, week=nxt + dt.timedelta(days=2))
    found = by_spot(body)
    assert len(found) == 35
    assert {day for day, _ in found} == {str(nxt + dt.timedelta(days=i)) for i in range(5)}
    assert at(body["source"]) == (str(MON), 1)
    assert not found[str(nxt), 1]["ok"]  # 다음 주에도 같은 수업
    assert not found[str(nxt), 2]["ok"]  # 이선생은 이번 주 1교시에 2반 수업이 있다
    assert not found[str(nxt), 4]["ok"]  # 출장
    assert (found[str(nxt), 5]["ok"], found[str(nxt), 5]["kind"]) == (True, "move")
    chains = [c["steps"] for c in body["chains"]]
    assert chains
    keys = ("date", "period_number", "group_id", "version")
    sent = [{k: {x: v[x] for x in keys} for k, v in step.items()} for step in chains[0]]
    assert client.post(BATCH, json={"swaps": sent}).status_code == 201


def test_targets(client: TestClient, s: SimpleNamespace) -> None:
    body = find(client, s.g1.id, 1)
    found = by_spot(body)
    assert len(found) == 34  # 5일 × 7교시에서 고른 칸을 뺀 것
    day = str(MON)
    # 2교시 이선생은 1교시에 2반 수업이 있고, 3교시에는 김선생이 2반에 있다
    assert (found[day, 2]["ok"], found[day, 2]["kind"]) == (False, "swap")
    assert found[day, 2]["reason"] == "이선생 선생님 수업이 겹칩니다 (T-1, T-2)"
    assert found[day, 3]["reason"] == "김선생 선생님 수업이 겹칩니다 (T-1, T-2)"
    assert found[day, 4] == {
        "date": day, "period_number": 4, "group_id": s.g1.id, "version": "empty",
        "kind": "move", "ok": True, "reason": None,
    }  # fmt: skip
    assert n_changes_unchanged(client)


def n_changes_unchanged(client: TestClient) -> bool:
    return client.get(URL, params={"date_from": str(MON)}).json() == []


def test_unavailable_cells(client: TestClient, s: SimpleNamespace, db: Session) -> None:
    db.add(Holiday(date=TUE, name="휴일"))
    db.add(SlotLock(date=MON, period_number=4, group_id=s.g1.id, created_by=s.admin.id))
    db.commit()
    away = change("cancel", None, teacher_id=s.t1.id)
    for body in (
        change("event", 2, group_id=s.g1.id),
        {**away, "date": "2099-03-11"},  # 김선생 수요일 출장
    ):
        assert client.post(URL, json=body).status_code == 201
    found = by_spot(find(client, s.g1.id, 1))
    assert not any(day == str(TUE) for day, _ in found)
    assert "고정된 칸" in found[str(MON), 4]["reason"]
    assert "행사" in found[str(MON), 2]["reason"]
    assert "우선순위가 더 높은 변경" in found["2099-03-11", 1]["reason"]
    assert found["2099-03-12", 1]["ok"]


def test_bad_source(client: TestClient, s: SimpleNamespace) -> None:
    for period, day in ((7, MON), (1, dt.date(2099, 3, 14))):
        params = {"date": str(day), "period_number": period, "group_id": s.g1.id}
        assert client.get(FIND, params=params).status_code == 422
    assert client.get(FIND, params={"date": str(MON)}).status_code == 422


def test_chain(client: TestClient, s: SimpleNamespace) -> None:
    """김선생 1교시와 이선생 2교시는 바로 못 바꾸지만, 이선생을 다른 칸으로 보내면 된다."""
    body = find(client, s.g1.id, 1)
    day = str(MON)
    assert paths(body)[0] == [((day, 2), (day, 3)), ((day, 1), (day, 2))]
    assert paths(body)[1] == [((day, 2), (day, 4)), ((day, 1), (day, 2))]
    # 3교시는 김선생이 2반에 있어 어떻게 해도 갈 수 없다
    assert {path[1][1] for path in paths(body)} == {(day, 2)}
    assert len(body["chains"]) == 3
    assert all(path[0][1] != (day, 1) for path in paths(body))

    res = client.post(BATCH, json={"swaps": body["chains"][0]["steps"], "memo": "출장"})
    assert res.status_code == 201, res.text
    assert len(res.json()["changes"]) == 4
    after = cells(client)
    assert after[2, s.g1.id]["teacher_ids"] == [s.t1.id]
    assert after[3, s.g1.id]["teacher_ids"] == [s.t2.id]
    assert after[1, s.g1.id]["teacher_ids"] == [s.t3.id]
    assert client.post("/api/admin/undo").status_code == 204  # 한 번에 취소된다
    assert n_changes_unchanged(client)


def test_every_answer_matches_saving(
    client: TestClient, seed: SimpleNamespace, db: Session
) -> None:
    """된다고 한 칸은 모두 저장되고, 안 된다고 한 칸은 모두 거절된다."""
    teachers = [seed.t1, seed.t2] + [Teacher(name=f"교사{i}") for i in range(3)]
    db.add_all(teachers[2:])
    db.flush()
    for weekday in (1, 2, 3):
        for period in (1, 2, 3, 4):
            for i, group in enumerate((seed.g1, seed.g2)):
                n = weekday * 3 + period + i * 2  # 같은 교시에 두 반의 교사가 다르다
                slot = BaseSlot(
                    term_id=seed.term.id,
                    weekday=weekday,
                    period_number=period,
                    subject_id=(seed.math if n % 2 else seed.korean).id,
                    effective_from=seed.term.start_date,
                )
                db.add(slot)
                db.flush()
                db.add(SlotGroup(slot_id=slot.id, group_id=group.id))
                db.add(SlotTeacher(slot_id=slot.id, teacher_id=teachers[n % 5].id))
    db.commit()
    trip = change("cancel", None, teacher_id=teachers[3].id)
    assert client.post(URL, json=trip).status_code == 201

    body = find(client, seed.g1.id, 2, TUE)
    results = {t["ok"] for t in body["targets"]}
    assert results == {True, False} and body["chains"]
    for target in body["targets"]:
        res = client.post(SWAP, json={"source": body["source"], "target": target})
        if target["reason"] == "같은 수업이라 바꿔도 그대로입니다":
            assert not target["ok"]
        else:
            assert (res.status_code == 201) == target["ok"], (target, res.text)
        if res.status_code == 201:
            assert client.post("/api/admin/undo").status_code == 204
    for chain in body["chains"]:
        # 취소하고 나면 지운 변경은 version에 남지 않으니 처음 받은 값을 그대로 쓸 수 있다
        res = client.post(BATCH, json={"swaps": chain["steps"]})
        assert res.status_code == 201, res.text
        assert client.post("/api/admin/undo").status_code == 204


# ---------- 한꺼번에 저장 ----------
def ref(s: SimpleNamespace, period: int, version: str) -> dict[str, object]:
    return {
        "date": str(MON), "period_number": period, "group_id": s.g1.id, "version": version,
    }  # fmt: skip


def test_batch_is_all_or_nothing(client: TestClient, s: SimpleNamespace, db: Session) -> None:
    now = {p: c["version"] for (p, g), c in cells(client).items() if g == s.g1.id}
    good = {"source": ref(s, 2, now[2]), "target": ref(s, 5, "empty")}
    bad = {"source": ref(s, 1, now[1]), "target": ref(s, 3, now[3])}
    assert "teacher_double" in codes(client.post(BATCH, json={"swaps": [good, bad]}))
    assert n_changes(db) == 0
    assert db.scalar(select(func.count()).select_from(ChangeLog)) == 0
    assert client.post(BATCH, json={"swaps": [good]}).status_code == 201
    logs = db.scalars(select(ChangeLog)).all()
    assert len(logs) == 2 and len({x.op_id for x in logs}) == 1


def test_batch_only_checks_final_result(client: TestClient, s: SimpleNamespace) -> None:
    """1↔2를 먼저 하면 잠깐 이선생이 겹치지만, 이어서 1교시 수업을 5교시로 옮기면 풀린다."""
    now = {p: c["version"] for (p, g), c in cells(client).items() if g == s.g1.id}
    first = {"source": ref(s, 1, now[1]), "target": ref(s, 2, now[2])}
    then = {"source": ref(s, 1, now[1]), "target": ref(s, 5, "empty")}
    assert client.post(BATCH, json={"swaps": [first]}).status_code == 409
    res = client.post(BATCH, json={"swaps": [first, then]})
    assert res.status_code == 201, res.text
    after = cells(client)
    assert after[2, s.g1.id]["teacher_ids"] == [s.t1.id]
    assert after[5, s.g1.id]["teacher_ids"] == [s.t2.id]


def test_version(client: TestClient, s: SimpleNamespace) -> None:
    """화면을 연 뒤에 칸이 바뀌었으면 저장하지 않는다."""
    before = cells(client)[1, s.g1.id]["version"]
    step = {"source": ref(s, 1, before), "target": ref(s, 6, "empty")}
    room = change("room", 1, group_id=s.g1.id, room_id=s.room.id)
    made = client.post(URL, json=room).json()
    second = cells(client)[1, s.g1.id]["version"]
    client.patch(f"{URL}/{made['id']}", json={"version": 1, "memo": "메모"})
    third = cells(client)[1, s.g1.id]["version"]
    assert len({before, second, third}) == 3
    for body in ({"swaps": [step]}, {"swaps": [{**step, "source": ref(s, 1, second)}]}):
        assert "먼저 수정" in client.post(BATCH, json=body).json()["detail"]
    assert client.post(SWAP, json=step).status_code == 409
    assert client.post(SWAP, json={**step, "source": ref(s, 1, third)}).status_code == 201
    no_version = {**step, "source": {**step["source"], "version": None}}  # type: ignore[dict-item]
    assert client.post(BATCH, json={"swaps": [no_version]}).status_code == 422


def test_permissions(teacher_client: TestClient, s: SimpleNamespace) -> None:
    params = {"date": str(MON), "period_number": 1, "group_id": s.g1.id}
    assert teacher_client.get(FIND, params=params).status_code in (401, 403)
    assert teacher_client.post(BATCH, json={"swaps": []}).status_code in (401, 403)
