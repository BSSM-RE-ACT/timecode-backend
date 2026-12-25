"""변경 등록 시 충돌 검증."""

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.tables import (
    AcademicEvent,
    BaseSlot,
    Change,
    ChangeLog,
    EventKind,
    Group,
    GroupParent,
    GroupType,
    Holiday,
    Room,
    SlotGroup,
    SlotLock,
    SlotTeacher,
    Teacher,
)

URL = "/api/changes"
MON = dt.date(2099, 3, 9)


def add_slot(
    db: Session,
    s: SimpleNamespace,
    period: int,
    groups: list[Group],
    teachers: list[Teacher],
    room: Room | None = None,
    subject: Any = None,
) -> None:
    slot = BaseSlot(
        term_id=s.term.id,
        weekday=1,
        period_number=period,
        subject_id=(subject or s.math).id,
        room_id=room.id if room else None,
        effective_from=s.term.start_date,
    )
    db.add(slot)
    db.flush()
    db.add_all(SlotGroup(slot_id=slot.id, group_id=g.id) for g in groups)
    db.add_all(SlotTeacher(slot_id=slot.id, teacher_id=t.id) for t in teachers)
    db.commit()


def change(type: str, period: int | None = 1, **kw: object) -> dict[str, object]:
    scope = "group" if "group_id" in kw else "teacher" if "teacher_id" in kw else "all"
    return {"date": str(MON), "period_number": period, "type": type, "scope": scope, **kw}


@pytest.fixture
def slots(db: Session, seed: SimpleNamespace) -> SimpleNamespace:
    """월 1교시: 1반 수학(김) / 2반 국어(이). 월 2교시: 1반 수학(김)."""
    add_slot(db, seed, 1, [seed.g1], [seed.t1])
    add_slot(db, seed, 1, [seed.g2], [seed.t2], subject=seed.korean)
    add_slot(db, seed, 2, [seed.g1], [seed.t1])
    return seed


def codes(res: Any) -> list[str]:
    assert res.status_code == 409, res.text
    return [c["code"] for c in res.json()["conflicts"]]


def n_changes(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(Change).where(Change.date == MON)) or 0


# ---------- 교사·교실·반 겹침 ----------
def test_teacher_double_booking(client: TestClient, slots: SimpleNamespace, db: Session) -> None:
    sub = change("substitute", group_id=slots.g1.id, new_teacher_id=slots.t2.id)
    res = client.post(URL, json=sub)
    assert codes(res) == ["teacher_double"]
    body = res.json()
    assert "이선생" in body["detail"] and "T-1, T-2" in body["detail"]
    assert body["conflicts"][0]["group_ids"] == sorted([slots.g1.id, slots.g2.id])
    # 저장도 이력도 남지 않는다
    assert n_changes(db) == 0
    assert db.scalar(select(func.count()).select_from(ChangeLog)) == 0
    # 이선생이 비는 2교시는 된다
    assert client.post(URL, json={**sub, "period_number": 2}).status_code == 201


def test_cancelled_class_frees_teacher(client: TestClient, slots: SimpleNamespace) -> None:
    assert client.post(URL, json=change("cancel", group_id=slots.g2.id)).status_code == 201
    sub = change("substitute", group_id=slots.g1.id, new_teacher_id=slots.t2.id)
    assert client.post(URL, json=sub).status_code == 201


def test_room_double_booking(client: TestClient, slots: SimpleNamespace, db: Session) -> None:
    room = {"room_id": slots.room.id}
    assert client.post(URL, json=change("room", group_id=slots.g1.id, **room)).status_code == 201
    other = change("room", group_id=slots.g2.id, **room)
    assert codes(client.post(URL, json=other)) == ["room_double"]


def test_home_room_counts_as_room(client: TestClient, slots: SimpleNamespace, db: Session) -> None:
    slots.g2.home_room_id = slots.room.id
    db.commit()
    res = client.post(URL, json=change("room", group_id=slots.g1.id, room_id=slots.room.id))
    assert codes(res) == ["room_double"]


def test_combined_class_is_not_conflict(
    client: TestClient, seed: SimpleNamespace, db: Session
) -> None:
    add_slot(db, seed, 1, [seed.g1, seed.g2], [seed.t1], seed.room)
    # 합반 전체 보강은 정상
    sub = change("substitute", teacher_id=seed.t1.id, new_teacher_id=seed.t2.id)
    assert client.post(URL, json=sub).status_code == 201
    # 합반 중 한 반만 다른 교실로 가면 교사가 두 곳에 있어야 한다
    other = Room(name="다른실")
    db.add(other)
    db.commit()
    res = client.post(URL, json=change("room", group_id=seed.g1.id, room_id=other.id))
    assert codes(res) == ["teacher_double"]


def test_class_and_split_group_overlap(
    client: TestClient, slots: SimpleNamespace, db: Session
) -> None:
    majors = [Group(code=c, type=GroupType.major, grade=1, name=c) for c in ("T-A", "T-B")]
    db.add_all(majors)
    db.flush()
    db.add_all(GroupParent(group_id=m.id, parent_group_id=slots.g1.id) for m in majors)
    db.commit()

    def makeup(period: int, g: Group) -> dict[str, object]:
        return change("substitute", period, group_id=g.id, subject_id=slots.math.id,
                      new_teacher_id=slots.t2.id)  # fmt: skip

    # 1반 수학 시간에 1반의 분반 보강
    assert codes(client.post(URL, json=makeup(2, majors[0]))) == ["group_double"]
    # 빈 교시면 되고, 분반 둘이 나란히 있는 것도 정상
    assert client.post(URL, json=makeup(5, majors[0])).status_code == 201
    other = {**makeup(5, majors[1]), "new_teacher_id": slots.t1.id}
    assert client.post(URL, json=other).status_code == 201


def test_existing_conflict_does_not_block_others(
    client: TestClient, slots: SimpleNamespace, db: Session
) -> None:
    g3 = Group(code="T-3", type=GroupType.class_, grade=1, name="테스트 3반")
    db.add(g3)
    db.commit()
    add_slot(db, slots, 1, [g3], [slots.t1], subject=slots.korean)  # 김선생이 이미 겹침
    res = client.post(URL, json=change("room", group_id=slots.g2.id, room_id=slots.room.id))
    assert res.status_code == 201, res.text
    # 겹친 것을 풀어 주는 변경도 막지 않는다
    assert client.post(URL, json=change("cancel", group_id=g3.id)).status_code == 201


# ---------- 고정된 칸 ----------
@pytest.mark.parametrize("by", ["date", "weekday", "teacher", "whole_period"])
def test_locked_slot(client: TestClient, slots: SimpleNamespace, db: Session, by: str) -> None:
    where: dict[str, object] = {
        "date": {"date": MON, "group_id": slots.g1.id},
        "weekday": {"weekday": 1, "group_id": slots.g1.id},
        "teacher": {"teacher_id": slots.t1.id},
        "whole_period": {},
    }[by]
    db.add(SlotLock(period_number=1, created_by=slots.admin.id, reason="평가 {1차}", **where))
    db.commit()
    res = client.post(URL, json=change("cancel", group_id=slots.g1.id))
    assert codes(res) == ["slot_locked"]
    assert "평가 {1차}" in res.json()["detail"]
    # 종일 휴강도 고정된 칸이 끼면 막힌다
    assert "slot_locked" in codes(client.post(URL, json=change("cancel", None)))
    # 다른 교시는 된다
    assert client.post(URL, json=change("cancel", 2, group_id=slots.g1.id)).status_code == 201


def test_lock_for_other_day_or_group(
    client: TestClient, slots: SimpleNamespace, db: Session
) -> None:
    db.add_all(
        [
            SlotLock(period_number=1, weekday=2, created_by=slots.admin.id),
            SlotLock(period_number=1, group_id=slots.g2.id, created_by=slots.admin.id),
        ]
    )
    db.commit()
    assert client.post(URL, json=change("cancel", group_id=slots.g1.id)).status_code == 201


# ---------- 수정 ----------
def test_update_is_validated(client: TestClient, slots: SimpleNamespace, db: Session) -> None:
    sub = change("substitute", 2, group_id=slots.g1.id, new_teacher_id=slots.t2.id)
    saved = client.post(URL, json=sub).json()
    one = f"{URL}/{saved['id']}"
    res = client.patch(one, json={"version": 1, "period_number": 1})
    assert codes(res) == ["teacher_double"]
    assert client.get(one).json() == saved  # 그대로
    assert client.patch(one, json={"version": 1, "memo": "메모"}).status_code == 200
    assert client.patch(one, json={"version": 2, "date": None}).status_code == 422


# ---------- 일괄 등록·미리 검증 ----------
def test_batch_swap(client: TestClient, slots: SimpleNamespace, db: Session) -> None:
    """1교시에 1반 김 ↔ 2반 이. 한 건씩이면 겹치지만 같이 보내면 된다."""
    pair = [
        change("swap", group_id=slots.g1.id, new_teacher_id=slots.t2.id),
        change("swap", group_id=slots.g2.id, new_teacher_id=slots.t1.id),
    ]
    assert codes(client.post(URL, json=pair[0])) == ["teacher_double"]
    res = client.post(f"{URL}/batch", json={"changes": pair})
    assert res.status_code == 201, res.text
    a, b = res.json()["changes"]
    assert a["swap_pair_id"] == b["swap_pair_id"] is not None
    assert res.json()["warnings"] == []
    assert db.scalar(select(func.count()).select_from(ChangeLog)) == 2


def test_delete_swap_removes_pair(client: TestClient, slots: SimpleNamespace, db: Session) -> None:
    """교체 한 건을 지우면 짝도 같이 지워진다."""
    pair = [
        change("swap", group_id=slots.g1.id, new_teacher_id=slots.t2.id),
        change("swap", group_id=slots.g2.id, new_teacher_id=slots.t1.id),
    ]
    a, _ = client.post(f"{URL}/batch", json={"changes": pair}).json()["changes"]
    assert client.delete(f"{URL}/{a['id']}").status_code == 204
    assert db.scalar(select(func.count()).select_from(Change)) == 0
    deletes = select(func.count()).select_from(ChangeLog).where(ChangeLog.action == "delete")
    assert db.scalar(deletes) == 2


def test_batch_is_all_or_nothing(client: TestClient, slots: SimpleNamespace, db: Session) -> None:
    items = [
        change("cancel", 2, group_id=slots.g1.id),
        change("substitute", group_id=slots.g1.id, new_teacher_id=slots.t2.id),
    ]
    assert codes(client.post(f"{URL}/batch", json={"changes": items})) == ["teacher_double"]
    assert n_changes(db) == 0
    assert client.post(f"{URL}/batch", json={"changes": []}).status_code == 422


def test_validate_does_not_save(client: TestClient, slots: SimpleNamespace, db: Session) -> None:
    sub = change("substitute", group_id=slots.g1.id, new_teacher_id=slots.t2.id)
    res = client.post(f"{URL}/validate", json={"changes": [sub]}).json()
    assert (res["ok"], [c["code"] for c in res["conflicts"]]) == (False, ["teacher_double"])
    ok = client.post(
        f"{URL}/validate", json={"changes": [change("cancel", group_id=slots.g1.id)]}
    ).json()
    assert ok == {"ok": True, "conflicts": [], "warnings": []}
    assert n_changes(db) == 0


# ---------- 경고 (등록은 된다) ----------
def warnings(client: TestClient, item: dict[str, object]) -> list[str]:
    res = client.post(f"{URL}/batch", json={"changes": [item]})
    assert res.status_code == 201, res.text
    return [w["code"] for w in res.json()["warnings"]]


def test_warnings_do_not_block(client: TestClient, slots: SimpleNamespace, db: Session) -> None:
    assert warnings(client, change("cancel", 7, group_id=slots.g1.id)) == ["no_effect"]
    assert warnings(client, change("swap", group_id=slots.g1.id)) == ["swap_unpaired"]


@pytest.mark.parametrize("off", ["holiday", "vacation", "out_of_term"])
def test_day_off_warning(client: TestClient, slots: SimpleNamespace, db: Session, off: str) -> None:
    if off == "holiday":
        db.add(Holiday(date=MON, name="휴일"))
    elif off == "vacation":
        db.add(AcademicEvent(start_date=MON, end_date=MON, title="방학", kind=EventKind.vacation))
    else:
        slots.term.end_date = MON - dt.timedelta(days=1)
    db.commit()
    assert warnings(client, change("cancel", group_id=slots.g1.id)) == ["no_effect"]


def test_permissions(anon: TestClient, teacher_client: TestClient) -> None:
    body = {"changes": [change("cancel")]}
    assert teacher_client.post(f"{URL}/batch", json=body).status_code == 403
    assert teacher_client.post(f"{URL}/validate", json=body).status_code == 403
