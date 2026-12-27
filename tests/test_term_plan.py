"""새 학기 시간표를 한 번에 저장하고 되돌리기."""

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import BaseSlot, ChangeLog, SlotGroup
from app.schemas.base_slot import PlanLesson
from app.services.term_plan import find_repeat

SLOTS, PLAN = "/api/base-slots", "/api/base-slots/plan"
START = "2099-03-02"  # 월


def lesson(seed: SimpleNamespace, weekday: int, period: int, **over: Any) -> dict[str, Any]:
    return {
        "weekday": weekday,
        "period_number": period,
        "subject_id": seed.math.id,
        "group_ids": [seed.g1.id],
        "teacher_ids": [seed.t1.id],
        **over,
    }


def plan(seed: SimpleNamespace, *lessons: dict[str, Any], **over: Any) -> dict[str, Any]:
    return {
        "term_id": seed.term.id,
        "effective_from": START,
        "group_ids": [seed.g1.id, seed.g2.id],
        "lessons": list(lessons),
        "replaces": [],
        **over,
    }


def current(client: TestClient, seed: SimpleNamespace) -> list[dict[str, Any]]:
    return client.get(SLOTS, params={"term_id": seed.term.id}).json()


def seen(slots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"id": s["id"], "version": s["version"]} for s in slots]


def content(slots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in s.items() if k not in ("version", "updated_at")} for s in slots]


def revert(client: TestClient, batch_id: int) -> int:
    return client.post(f"/api/admin/import/{batch_id}/revert").status_code


def test_save_and_revert(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    res = client.post(
        PLAN,
        json=plan(
            seed,
            lesson(seed, 1, 1),
            lesson(seed, 1, 2, group_ids=[seed.g1.id, seed.g2.id]),
            lesson(seed, 1, 1, group_ids=[seed.g2.id], teacher_ids=[seed.t2.id]),
        ),
    )
    assert res.status_code == 201, res.text
    first = current(client, seed)
    assert (res.json()["created"], res.json()["replaced"], len(first)) == (3, 0, 3)
    assert all(s["effective_from"] == START for s in first)

    # 4월부터 1반만 새로 짠다. 합반 수업이 있어 2반도 함께 넣어야 한다
    april = {"effective_from": "2099-04-06"}
    only_g1 = plan(seed, lesson(seed, 2, 3), group_ids=[seed.g1.id], **april)
    old_g1 = [s for s in first if seed.g1.id in s["group_ids"]]
    res = client.post(PLAN, json=only_g1 | {"replaces": seen(old_g1)})
    assert res.status_code == 409
    assert "합반" in res.json()["detail"]

    res = client.post(PLAN, json=plan(seed, lesson(seed, 2, 3), replaces=seen(first), **april))
    assert res.status_code == 201, res.text
    slots = current(client, seed)
    ended = [s for s in slots if s["effective_to"]]
    assert {s["effective_to"] for s in ended} == {"2099-04-05"}
    assert len(ended) == 3 and len(slots) == 4

    # 이력에는 업로드처럼 한 묶음으로 보이고, 한 번에 되돌아간다
    batch_id = res.json()["batch_id"]
    logs = db.scalars(select(ChangeLog).where(ChangeLog.batch_id == batch_id)).all()
    assert sorted(x.action for x in logs) == ["create", "update", "update", "update"]
    assert client.get("/api/admin/logs").json() == []
    assert revert(client, batch_id) == 204
    assert content(current(client, seed)) == content(first)


def test_same_start_replaces_and_keeps_afterschool(
    client: TestClient, seed: SimpleNamespace, db: Session
) -> None:
    client.post(PLAN, json=plan(seed, lesson(seed, 1, 1)))
    regular = current(client, seed)
    evening = BaseSlot(
        term_id=seed.term.id,
        weekday=1,
        period_number=8,
        subject_id=seed.korean.id,
        effective_from=dt.date.fromisoformat(START),
    )
    db.add(evening)
    db.flush()
    db.add(SlotGroup(slot_id=evening.id, group_id=seed.g1.id))
    db.commit()
    first = current(client, seed)
    res = client.post(PLAN, json=plan(seed, lesson(seed, 5, 7), replaces=seen(regular)))
    assert res.status_code == 201, res.text
    kept, slot = current(client, seed)
    assert kept["id"] == evening.id
    assert (slot["weekday"], slot["period_number"]) == (5, 7)
    assert revert(client, res.json()["batch_id"]) == 204
    assert content(current(client, seed)) == content(first)


def test_stale_screen(client: TestClient, seed: SimpleNamespace) -> None:
    client.post(PLAN, json=plan(seed, lesson(seed, 1, 1)))
    res = client.post(PLAN, json=plan(seed, lesson(seed, 2, 1)))
    assert res.status_code == 409
    assert len(current(client, seed)) == 1


def test_conflicts_save_nothing(client: TestClient, seed: SimpleNamespace) -> None:
    # 같은 교사가 두 반에
    res = client.post(
        PLAN, json=plan(seed, lesson(seed, 1, 1), lesson(seed, 1, 1, group_ids=[seed.g2.id]))
    )
    assert res.status_code == 409
    assert {c["code"] for c in res.json()["conflicts"]} == {"teacher_double"}
    assert current(client, seed) == []

    # 바꾸지 않는 반이 쓰는 교실과 겹침
    other = lesson(seed, 1, 1, group_ids=[seed.g2.id], teacher_ids=[], room_id=seed.room.id)
    assert client.post(PLAN, json=plan(seed, other)).status_code == 201
    mine = lesson(seed, 1, 1, room_id=seed.room.id)
    res = client.post(PLAN, json=plan(seed, mine, group_ids=[seed.g1.id]))
    assert res.status_code == 409
    assert {c["code"] for c in res.json()["conflicts"]} == {"room_double"}


@pytest.mark.parametrize(
    "over",
    [
        {"effective_from": "2099-02-28"},  # 학기 전
        {"group_ids": [999_999]},
        {"lessons": []},
    ],
)
def test_invalid(client: TestClient, seed: SimpleNamespace, over: dict[str, Any]) -> None:
    res = client.post(PLAN, json=plan(seed, lesson(seed, 1, 1)) | over)
    assert res.status_code == 422, res.text


def test_past_start(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    seed.term.start_date = dt.date.today() - dt.timedelta(days=30)
    db.commit()
    yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    res = client.post(PLAN, json=plan(seed, lesson(seed, 1, 1), effective_from=yesterday))
    assert res.status_code == 422
    assert "지난" in res.json()["detail"]


def test_class_twice_at_once(client: TestClient, seed: SimpleNamespace) -> None:
    twice = [lesson(seed, 3, 2), lesson(seed, 3, 2, teacher_ids=[seed.t2.id])]
    assert find_repeat(PlanLesson(**x) for x in twice) == (seed.g1.id, 3, 2)
    res = client.post(PLAN, json=plan(seed, *twice))
    assert res.status_code == 422
    assert "T-1 수요일 2교시" in res.json()["detail"]


def test_permission(teacher_client: TestClient, seed: SimpleNamespace) -> None:
    assert teacher_client.post(PLAN, json=plan(seed, lesson(seed, 1, 1))).status_code == 403
