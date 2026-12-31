"""기본 시간표의 교실만 매주 바꾸고 되돌리기."""

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.tables import Room

SLOTS, ROOMS = "/api/base-slots", "/api/base-slots/rooms"
START, APRIL = "2099-03-02", "2099-04-06"  # 둘 다 월요일


def add(client: TestClient, seed: SimpleNamespace, **over: Any) -> dict[str, Any]:
    body = {
        "term_id": seed.term.id,
        "weekday": 1,
        "period_number": 1,
        "subject_id": seed.math.id,
        "effective_from": START,
        "group_ids": [seed.g1.id],
        "teacher_ids": [seed.t1.id],
    }
    res = client.post(SLOTS, json=body | over)
    assert res.status_code == 201, res.text
    return res.json()


def rooms(room_id: int | None, *slots: dict[str, Any], start: str = APRIL) -> dict[str, Any]:
    picked = [{"id": s["id"], "version": s["version"], "room_id": room_id} for s in slots]
    return {"effective_from": start, "slots": picked}


def current(client: TestClient, seed: SimpleNamespace) -> list[dict[str, Any]]:
    return client.get(SLOTS, params={"term_id": seed.term.id}).json()


def content(slots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in s.items() if k not in ("version", "updated_at")} for s in slots]


def shown_room(client: TestClient, seed: SimpleNamespace, week: str) -> int | None:
    board = client.get("/api/timetable/board", params={"week": week}).json()
    [cell] = [c for c in board["days"][0]["cells"] if c["group_id"] == seed.g1.id]
    return cell["room_id"]


def test_from_day_and_revert(client: TestClient, seed: SimpleNamespace) -> None:
    joint = add(client, seed, group_ids=[seed.g1.id, seed.g2.id], effective_to="2099-06-30")
    first = current(client, seed)
    res = client.post(ROOMS, json=rooms(seed.room.id, joint))
    assert res.status_code == 201, res.text
    assert res.json()["changed"] == 1

    # 지난 시간표는 그대로, 고른 날부터만 바뀐다. 합반·교사·끝나는 날은 이어받는다
    old, new = current(client, seed)
    assert (old["room_id"], old["effective_to"]) == (None, "2099-04-05")
    assert (new["room_id"], new["effective_from"]) == (seed.room.id, APRIL)
    same = ("group_ids", "teacher_ids", "subject_id", "weekday", "period_number")
    assert [new[k] for k in same] == [joint[k] for k in same]
    assert new["effective_to"] == "2099-06-30"
    assert shown_room(client, seed, "2099-03-30") is None
    assert shown_room(client, seed, APRIL) == seed.room.id

    assert client.get("/api/admin/logs").json()[0]["action"] == "create"  # add()의 기록뿐
    assert len(client.get("/api/admin/logs").json()) == 1
    assert client.get("/api/admin/import").json()[0]["row_counts"] == {"교실 변경": 1}
    batch = res.json()["batch_id"]
    assert client.post(f"/api/admin/import/{batch}/revert").status_code == 204
    assert content(current(client, seed)) == content(first)


def test_not_started_yet_and_back_to_home(client: TestClient, seed: SimpleNamespace) -> None:
    slot = add(client, seed, effective_from=APRIL, room_id=seed.room.id)
    other = add(client, seed, period_number=2, effective_from=APRIL)
    res = client.post(ROOMS, json=rooms(None, slot, other, start=START))
    assert res.status_code == 201, res.text
    assert res.json()["changed"] == 1  # 원래 비어 있던 칸은 세지 않는다
    changed, same = current(client, seed)
    assert (changed["id"], changed["room_id"], changed["effective_from"]) == (
        slot["id"],
        None,
        APRIL,
    )
    assert same["version"] == other["version"]
    assert client.post(ROOMS, json=rooms(None, same)).status_code == 422  # 바뀐 게 없음


def test_room_taken_saves_nothing(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    add(client, seed, group_ids=[seed.g2.id], teacher_ids=[seed.t2.id], room_id=seed.room.id)
    mine = add(client, seed)
    free = add(client, seed, period_number=2)
    before = current(client, seed)
    res = client.post(ROOMS, json=rooms(seed.room.id, mine, free))
    assert res.status_code == 409
    assert {c["code"] for c in res.json()["conflicts"]} == {"room_double"}
    assert current(client, seed) == before

    # 두 반이 같은 시간에 서로 교실을 바꾸는 것은 된다
    lab = Room(name="테스트실2")
    db.add(lab)
    db.commit()
    [theirs] = [s for s in before if s["group_ids"] == [seed.g2.id]]
    body = rooms(seed.room.id, mine)
    body["slots"] += rooms(lab.id, theirs)["slots"]
    assert client.post(ROOMS, json=body).status_code == 201


def test_revert_checks_rooms(client: TestClient, seed: SimpleNamespace) -> None:
    """그사이 비운 교실에 다른 반이 들어왔으면 되돌리지 않는다."""
    slot = add(client, seed, room_id=seed.room.id)
    batch = client.post(ROOMS, json=rooms(None, slot)).json()["batch_id"]
    add(
        client,
        seed,
        group_ids=[seed.g2.id],
        teacher_ids=[seed.t2.id],
        room_id=seed.room.id,
        effective_from=APRIL,
    )
    before = current(client, seed)
    res = client.post(f"/api/admin/import/{batch}/revert")
    assert res.status_code == 409
    assert {c["code"] for c in res.json()["conflicts"]} == {"room_double"}
    assert current(client, seed) == before


def test_rejected(client: TestClient, seed: SimpleNamespace) -> None:
    slot = add(client, seed, effective_to="2099-03-31")
    room = seed.room.id
    yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    cases: list[tuple[dict[str, Any], int]] = [
        (rooms(room, slot | {"version": 9}, start=START), 409),
        (rooms(room, slot | {"id": 999_999}, start=START), 409),
        (rooms(999_999, slot, start=START), 404),
        (rooms(room, slot, slot, start=START), 422),
        (rooms(room, slot, start=yesterday), 422),
        (rooms(room, slot), 422),  # 3월에 끝난 수업
    ]
    for body, status in cases:
        res = client.post(ROOMS, json=body)
        assert res.status_code == status, res.text
    assert current(client, seed) == [slot]


@pytest.mark.usefixtures("seed")
def test_permission(teacher_client: TestClient) -> None:
    body = rooms(None, {"id": 1, "version": 1})
    assert teacher_client.post(ROOMS, json=body).status_code == 403
