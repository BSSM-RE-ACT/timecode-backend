"""이력 목록·실행 취소·되돌리기·업로드 되돌리기·칸 고정."""

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models.tables import (
    BaseSlot,
    Change,
    ChangeLog,
    Group,
    ImportBatch,
    Roster,
    Subject,
    Teacher,
    Term,
    UndoStack,
    User,
)
from tests.conftest import _login
from tests.test_conflicts import MON, URL, add_slot, change, codes, slots  # noqa: F401
from tests.test_workbook_import import workbook

LOGS, LOCKS, BASE = "/api/admin/logs", "/api/admin/locks", "/api/base-slots"


def ok(res: Any, status: int = 204) -> Any:
    assert res.status_code == status, res.text
    return res.json() if status != 204 else None


def post(client: TestClient, **kw: Any) -> dict[str, Any]:
    return ok(client.post(URL, json=change(**kw)), 201)


def undo(client: TestClient) -> Any:
    return client.post("/api/admin/undo")


def redo(client: TestClient) -> Any:
    return client.post("/api/admin/redo")


def logs(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    return ok(client.get(LOGS, params=params), 200)


def without(c: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in c.items() if k not in {"version", "updated_at", *keys}}


# ---------- 실행 취소·다시 실행 ----------
def test_undo_redo_each_kind_of_write(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    made = post(client, type="cancel", group_id=slots.g1.id, memo="출장")
    url = f"{URL}/{made['id']}"
    ok(client.patch(url, json={"version": 1, "memo": "연수"}), 200)
    ok(client.delete(url))

    ok(undo(client))  # 삭제 취소
    back = client.get(url).json()
    assert without(back) == without(made, "memo") | {"memo": "연수"}
    assert back["version"] == 3  # 지우기 전 화면이 들고 있던 version으로는 고칠 수 없다
    assert client.patch(url, json={"version": 2, "memo": "x"}).status_code == 409
    ok(undo(client))  # 수정 취소
    assert without(client.get(url).json()) == without(made)
    ok(undo(client))  # 등록 취소
    assert client.get(url).status_code == 404
    assert undo(client).json()["detail"] == "실행 취소할 작업이 없습니다"

    for _ in range(2):
        ok(redo(client))
    assert client.get(url).json()["memo"] == "연수"
    ok(redo(client))
    assert client.get(url).status_code == 404
    assert redo(client).status_code == 409
    ok(undo(client))
    assert client.get(url).status_code == 200


def test_new_work_clears_redo(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    post(client, type="cancel", group_id=slots.g1.id)
    ok(undo(client))
    kept = post(client, type="cancel", group_id=slots.g2.id)
    assert redo(client).status_code == 409
    ok(undo(client))
    assert client.get(f"{URL}/{kept['id']}").status_code == 404
    assert undo(client).status_code == 409  # 이미 취소한 첫 작업은 다시 나오지 않는다


def test_undo_swap_restores_both(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    cell = {"date": str(MON), "group_id": slots.g1.id}
    body = {"source": {**cell, "period_number": 1}, "target": {**cell, "period_number": 5}}
    ok(client.post(f"{URL}/swap", json=body), 201)
    ok(undo(client))
    assert db.scalar(select(func.count()).select_from(Change)) == 0
    ok(redo(client))
    pairs = db.scalars(select(Change.swap_pair_id)).all()
    assert len(pairs) == 2 and pairs[0] == pairs[1] is not None


def test_undo_is_per_user_and_recent(
    client: TestClient,
    slots: SimpleNamespace,  # noqa: F811
    db: Session,
) -> None:
    mine = post(client, type="cancel", group_id=slots.g1.id)
    other = User(email="other@bssm.hs.kr", name="다른 관리자", roles=["admin"])
    db.add(other)
    db.commit()
    _login(other)
    assert undo(client).status_code == 409
    _login(slots.admin)
    db.execute(update(UndoStack).values(created_at=func.now() - dt.timedelta(hours=13)))
    db.commit()
    assert undo(client).status_code == 409
    assert client.get(f"{URL}/{mine['id']}").status_code == 200


def test_stale_undo_is_dropped(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    """다른 사람이 고친 작업은 취소하지 못하고, 그 앞의 작업은 계속 취소할 수 있다."""
    first = post(client, type="cancel", group_id=slots.g1.id)
    second = post(client, type="cancel", group_id=slots.g2.id)
    other = User(email="other@bssm.hs.kr", name="다른 관리자", roles=["admin"])
    db.add(other)
    db.commit()
    _login(other)
    ok(client.patch(f"{URL}/{second['id']}", json={"version": 1, "memo": "수정"}), 200)
    _login(slots.admin)
    assert "다시 수정된" in undo(client).json()["detail"]
    assert client.get(f"{URL}/{second['id']}").json()["memo"] == "수정"
    ok(undo(client))
    assert client.get(f"{URL}/{first['id']}").status_code == 404


def test_undo_checks_conflicts(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    """휴강을 취소하면 그 사이 다른 반 보강에 들어간 교사가 겹친다."""
    cancelled = post(client, type="cancel", group_id=slots.g1.id)
    other = User(email="other@bssm.hs.kr", name="다른 관리자", roles=["admin"])
    db.add(other)
    db.commit()
    _login(other)
    post(client, type="substitute", group_id=slots.g2.id, new_teacher_id=slots.t1.id)
    _login(slots.admin)
    assert codes(undo(client)) == ["teacher_double"]
    assert client.get(f"{URL}/{cancelled['id']}").status_code == 200
    # 그냥 지우는 것도, 이력에서 되돌리는 것도 같은 이유로 막는다
    assert codes(client.delete(f"{URL}/{cancelled['id']}")) == ["teacher_double"]
    log = next(x for x in logs(client) if x["entity_id"] == cancelled["id"])
    assert codes(client.post(f"{LOGS}/{log['id']}/revert")) == ["teacher_double"]


def test_undo_base_slot(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    url = f"{BASE}/{client.get(BASE, params={'group_id': slots.g1.id}).json()[0]['id']}"
    before = client.get(url).json()
    ok(client.patch(url, json={"version": 1, "teacher_ids": [], "period_number": 6}), 200)
    ok(undo(client))
    assert without(client.get(url).json()) == without(before)
    ok(client.delete(url, params={"version": 3}))
    ok(undo(client))
    assert without(client.get(url).json()) == without(before)


# ---------- 이력 ----------
def test_log_list_and_filters(client: TestClient, slots: SimpleNamespace, db: Session) -> None:  # noqa: F811
    a = post(client, type="cancel", group_id=slots.g1.id)
    ok(client.patch(f"{URL}/{a['id']}", json={"version": 1, "memo": "m"}), 200)
    lock = ok(client.post(LOCKS, json={"weekday": 2, "period_number": 1}), 201)
    db.add(
        ChangeLog(entity="subjects", entity_id=1, action="create", user_id=slots.admin.id,
                  source="web")
    )  # fmt: skip
    db.commit()
    rows = logs(client)
    assert [(r["entity"], r["action"], r["can_revert"]) for r in rows] == [
        ("slot_lock", "create", True),
        ("change", "update", True),
        ("change", "create", False),  # 뒤에 다시 수정됨
    ]
    assert rows[0]["user_name"] == "관리자"
    assert rows[1]["before"]["memo"] is None and rows[1]["after"]["memo"] == "m"
    assert [r["id"] for r in logs(client, offset=1, limit=1)] == [rows[1]["id"]]
    assert [r["entity_id"] for r in logs(client, entity="slot_lock")] == [lock["id"]]
    assert logs(client, source="mcp") == []
    created = dt.datetime.fromisoformat(rows[0]["created_at"])
    day = created.astimezone(dt.timezone(dt.timedelta(hours=9))).date()
    assert len(logs(client, date_from=day, date_to=day)) == 3
    assert logs(client, date_from=day + dt.timedelta(days=1)) == []
    assert logs(client, date_to=day - dt.timedelta(days=1)) == []


def test_revert_log(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    a = post(client, type="cancel", group_id=slots.g1.id)
    ok(client.patch(f"{URL}/{a['id']}", json={"version": 1, "memo": "m"}), 200)
    updated, created = logs(client)
    assert client.post(f"{LOGS}/{created['id']}/revert").status_code == 409
    ok(client.post(f"{LOGS}/{updated['id']}/revert"))
    assert client.get(f"{URL}/{a['id']}").json()["memo"] is None
    assert client.post(f"{LOGS}/{updated['id']}/revert").status_code == 409  # 두 번은 안 된다
    ok(undo(client))  # 되돌린 것도 취소할 수 있다
    assert client.get(f"{URL}/{a['id']}").json()["memo"] == "m"
    url = f"{URL}/{a['id']}"
    for _ in range(2):  # 두 번 지웠으면 마지막에 지운 것만 되살릴 수 있다
        ok(client.delete(url))
        deleted = [x["can_revert"] for x in logs(client) if x["action"] == "delete"]
        assert deleted == [True] + [False] * (len(deleted) - 1)
        ok(client.post(f"{LOGS}/{logs(client)[0]['id']}/revert"))
    assert client.post(f"{LOGS}/999999999/revert").status_code == 404


@pytest.mark.parametrize("old", [False, True])
def test_revert_one_swap_of_batch(
    client: TestClient,
    slots: SimpleNamespace,  # noqa: F811
    db: Session,
    old: bool,
) -> None:
    """한 번에 저장한 것 중 교체 한 묶음만 되돌린다. old: 작업 번호가 없던 때의 이력."""
    swap = [
        change("swap", p, group_id=slots.g1.id, subject_id=slots.math.id,
               new_teacher_id=slots.t1.id)
        for p in (1, 2)
    ]  # fmt: skip
    body = {"changes": [*swap, change("cancel", 1, group_id=slots.g2.id)]}
    made = ok(client.post(f"{URL}/batch", json=body), 201)["changes"]
    if old:
        db.execute(update(ChangeLog).values(op_id=None))
        db.commit()
    log = next(x for x in logs(client) if x["entity_id"] == made[0]["id"])
    ok(client.post(f"{LOGS}/{log['id']}/revert"))
    db.expire_all()
    assert db.scalars(select(Change.id)).all() == [made[2]["id"]]


def ref(client: TestClient, group_id: int, period: int) -> dict[str, Any]:
    cell = shown(client, group_id).get(period)
    at = {"date": str(MON), "period_number": period, "group_id": group_id}
    return {**at, "version": cell["version"] if cell else "empty"}


def shown(client: TestClient, group_id: int) -> dict[int, dict[str, Any]]:
    board = ok(client.get("/api/timetable/board", params={"week": str(MON)}), 200)
    [day] = [d for d in board["days"] if d["date"] == str(MON)]
    return {c["period_number"]: c for c in day["cells"] if c["group_id"] == group_id}


def subjects(client: TestClient, group_id: int) -> dict[int, int]:
    """교시 → 과목. 수업이 있는 칸만."""
    cells = shown(client, group_id).items()
    return {p: c["subject_id"] for p, c in cells if c["status"] in ("normal", "changed")}


@pytest.fixture
def two(client: TestClient, db: Session, seed: SimpleNamespace) -> SimpleNamespace:
    """1반 월 1교시 수학(김), 2교시 국어(이)."""
    add_slot(db, seed, 1, [seed.g1], [seed.t1])
    add_slot(db, seed, 2, [seed.g1], [seed.t2], subject=seed.korean)
    return seed


def move(client: TestClient, group_id: int, *steps: tuple[int, int]) -> None:
    swaps = [
        {"source": ref(client, group_id, a), "target": ref(client, group_id, b)} for a, b in steps
    ]
    ok(client.post(f"{URL}/swap-batch", json={"swaps": swaps}), 201)


@pytest.mark.parametrize("by", ["delete", "log"])
def test_revert_covered_swap(client: TestClient, two: SimpleNamespace, by: str) -> None:
    """옮기고 빈 자리에 다른 수업을 또 옮겼으면, 나중 것부터 되돌려야 수업이 사라지지 않는다."""
    g = two.g1.id
    before = subjects(client, g)
    move(client, g, (1, 5))
    move(client, g, (2, 1))
    moved = subjects(client, g)
    assert moved == {1: two.korean.id, 5: two.math.id}
    first, last = (shown(client, g)[p]["change_ids"][-1] for p in (5, 1))
    rows = {x["entity_id"]: x for x in logs(client)}
    assert (rows[first]["can_revert"], rows[last]["can_revert"]) == (False, True)

    def revert(change_id: int) -> Any:
        if by == "log":
            return client.post(f"{LOGS}/{rows[change_id]['id']}/revert")
        return client.delete(f"{URL}/{change_id}")

    assert revert(first).status_code == 409
    assert subjects(client, g) == moved
    ok(revert(last))
    ok(revert(first))
    assert subjects(client, g) == before


@pytest.mark.parametrize("by", ["delete", "log"])
@pytest.mark.parametrize("period", [1, 2, 5])
def test_revert_chain_together(
    client: TestClient, two: SimpleNamespace, by: str, period: int
) -> None:
    """한 번에 저장한, 이어진 교체는 어느 칸에서 되돌려도 전부 원래대로 돌아간다."""
    g = two.g1.id
    before = subjects(client, g)
    move(client, g, (1, 2), (2, 5))
    assert subjects(client, g) != before
    change_id = shown(client, g)[period]["change_ids"][-1]
    if by == "log":
        log = next(x for x in logs(client) if x["entity_id"] == change_id)
        ok(client.post(f"{LOGS}/{log['id']}/revert"))
    else:
        ok(client.delete(f"{URL}/{change_id}"))
    assert subjects(client, g) == before
    ok(undo(client))
    assert subjects(client, g) != before


def test_separate_swaps_revert_alone(client: TestClient, two: SimpleNamespace) -> None:
    """한 번에 저장했어도 시간이 이어지지 않은 교체는 따로 되돌린다."""
    g = two.g1.id
    move(client, g, (1, 5), (2, 6))
    ok(client.delete(f"{URL}/{shown(client, g)[5]['change_ids'][-1]}"))
    assert subjects(client, g) == {1: two.math.id, 6: two.korean.id}


def test_undo_swap_changed_by_other(client: TestClient, two: SimpleNamespace, db: Session) -> None:
    """내가 옮긴 수업을 다른 사람이 휴강했으면, 내 교체 취소로 다른 수업이 휴강되면 안 된다."""
    move(client, two.g1.id, (1, 2))
    other = User(email="other@bssm.hs.kr", name="다른 관리자", roles=["admin"])
    db.add(other)
    db.commit()
    _login(other)
    post(client, type="cancel", group_id=two.g1.id)
    _login(two.admin)
    assert undo(client).status_code == 409
    assert subjects(client, two.g1.id) == {2: two.math.id}


# ---------- 칸 고정 ----------
def test_lock_crud_and_effect(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    a = post(client, type="cancel", group_id=slots.g1.id)
    body = {"weekday": 1, "period_number": 1, "group_id": slots.g1.id, "reason": "시험 감독"}
    lock = ok(client.post(LOCKS, json=body), 201)
    assert client.get(LOCKS).json() == [lock]
    assert lock["date"] is None and lock["reason"] == "시험 감독"

    url = f"{URL}/{a['id']}"
    assert codes(client.delete(url)) == ["slot_locked"]
    assert (
        codes(client.patch(url, json={"version": 1, "date": "2099-03-16"})) == ["slot_locked"] * 2
    )
    log = logs(client, entity="change")[0]
    assert codes(client.post(f"{LOGS}/{log['id']}/revert")) == ["slot_locked"]
    ok(client.patch(url, json={"version": 1, "memo": "메모는 고칠 수 있다"}), 200)

    ok(client.delete(f"{LOCKS}/{lock['id']}"))
    assert client.delete(f"{LOCKS}/{lock['id']}").status_code == 404
    ok(client.delete(url))
    ok(undo(client))
    ok(undo(client))
    assert without(client.get(LOCKS).json()[0]) == without(lock)


def test_lock_validation(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    both = {"date": str(MON), "weekday": 1, "period_number": 1}
    assert client.post(LOCKS, json=both).status_code == 422
    assert client.post(LOCKS, json={"weekday": 1}).status_code == 422
    missing = {"period_number": 1, "group_id": 999_999_999}
    assert client.post(LOCKS, json=missing).status_code == 409


# ---------- 날짜 이동·기본 시간표 충돌 ----------
def test_moving_change_checks_the_day_it_leaves(
    client: TestClient,
    slots: SimpleNamespace,  # noqa: F811
) -> None:
    cancelled = post(client, type="cancel", group_id=slots.g1.id)
    post(client, type="substitute", group_id=slots.g2.id, new_teacher_id=slots.t1.id)
    res = client.patch(f"{URL}/{cancelled['id']}", json={"version": 1, "date": "2099-03-16"})
    assert codes(res) == ["teacher_double"]
    assert client.get(f"{URL}/{cancelled['id']}").json()["date"] == str(MON)


def test_delete_with_version(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    a = post(client, type="cancel", group_id=slots.g1.id)
    ok(client.patch(f"{URL}/{a['id']}", json={"version": 1, "memo": "m"}), 200)
    assert client.delete(f"{URL}/{a['id']}", params={"version": 1}).status_code == 409
    ok(client.delete(f"{URL}/{a['id']}", params={"version": 2}))
    slot = client.get(BASE, params={"group_id": slots.g2.id}).json()[0]
    assert client.delete(f"{BASE}/{slot['id']}", params={"version": 9}).status_code == 409


def test_base_slot_conflicts(client: TestClient, slots: SimpleNamespace) -> None:  # noqa: F811
    """기본 시간표를 고칠 때 다른 칸이나 이미 등록한 변경과 겹치면 막는다."""
    body = {
        "term_id": slots.term.id,
        "weekday": 1,
        "period_number": 2,
        "subject_id": slots.math.id,
        "effective_from": "2099-04-01",
        "group_ids": [slots.g2.id],
        "teacher_ids": [slots.t1.id],
    }
    res = client.post(BASE, json=body)
    assert set(codes(res)) == {"teacher_double"}
    assert res.json()["conflicts"][0]["date"] == "2099-04-06"
    ended = {**body, "effective_from": "2099-03-01", "effective_to": "2099-03-01"}
    ok(client.post(BASE, json=ended), 201)  # 열리는 날이 없는 칸은 겹치지 않는다

    slot = ok(client.post(BASE, json={**body, "teacher_ids": [slots.t2.id]}), 201)
    patch = {"version": 1, "teacher_ids": [slots.t1.id]}
    assert "teacher_double" in codes(client.patch(f"{BASE}/{slot['id']}", json=patch))
    assert client.get(f"{BASE}/{slot['id']}").json()["version"] == 1

    # 그날만 1반 2교시에 들어가 있는 이선생
    sub = change("substitute", 2, group_id=slots.g1.id, new_teacher_id=slots.t2.id)
    ok(client.post(URL, json={**sub, "date": "2099-03-23"}), 201)
    early = {"version": 1, "effective_from": "2099-03-01"}
    res = client.patch(f"{BASE}/{slot['id']}", json=early)
    assert [c["date"] for c in res.json()["conflicts"]] == ["2099-03-23"]
    null = client.patch(f"{BASE}/{slot['id']}", json={"version": 1, "effective_from": None})
    assert null.status_code == 422


# ---------- 업로드 되돌리기 ----------
def upload(client: TestClient, db: Session, content: bytes) -> int:
    files = {"file": ("t.xlsx", content)}
    preview = client.post("/api/admin/import/dry-run", files=files)
    assert preview.json() == {"violations": []}, preview.text
    db.commit()  # 요청마다 새 세션인 실제 서버처럼
    headers = {"If-Match": preview.headers["ETag"]}
    return ok(client.post("/api/admin/import/commit", files=files, headers=headers), 200)[
        "batch_id"
    ]


def counts(db: Session) -> list[int]:
    models = (Term, Subject, Teacher, Roster, Group, BaseSlot)
    return [db.scalar(select(func.count()).select_from(m)) or 0 for m in models]


def test_revert_import(client: TestClient, db: Session) -> None:
    empty = counts(db)
    first = upload(client, db, workbook())
    [slot_id] = db.scalars(select(BaseSlot.id)).all()
    second = upload(client, db, workbook(starts="2027-04-06"))
    batches = client.get("/api/admin/import").json()
    assert [b["id"] for b in batches] == [second, first]
    assert batches[0]["row_counts"]["기본시간표"] == 1 and batches[0]["reverted_at"] is None
    assert logs(client) == []  # 업로드로 생긴 이력은 묶음으로만 보인다

    res = client.post(f"/api/admin/import/{first}/revert")
    assert res.status_code == 409 and "나중에 한 업로드" in res.json()["detail"]
    ok(client.post(f"/api/admin/import/{second}/revert"))
    db.expire_all()
    assert [s.effective_to for s in db.scalars(select(BaseSlot))] == [None]
    assert client.post(f"/api/admin/import/{second}/revert").status_code == 409
    assert db.get_one(ImportBatch, second).reverted_at is not None

    ok(client.post(f"/api/admin/import/{first}/revert"))
    assert counts(db) == empty
    history = ChangeLog.entity == "base_slot", ChangeLog.entity_id == slot_id
    actions = db.scalars(select(ChangeLog.action).where(*history).order_by(ChangeLog.id)).all()
    assert actions == ["create", "update", "update", "delete"]
    assert client.post("/api/admin/import/999999/revert").status_code == 404
    upload(client, db, workbook())  # 되돌린 파일을 다시 올릴 수 있다


def test_revert_import_keeps_what_is_used(client: TestClient, db: Session) -> None:
    """업로드로 처음 생긴 교사를 그 뒤 등록한 변경이 쓰고 있으면 그 교사는 남긴다."""
    batch = upload(client, db, workbook())
    teacher = db.scalars(select(Teacher).where(Teacher.name == "허수진")).one()
    body = {"date": "2027-03-09", "scope": "teacher", "teacher_id": teacher.id, "type": "cancel"}
    ok(client.post(URL, json=body), 201)
    ok(client.post(f"/api/admin/import/{batch}/revert"))
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(BaseSlot)) == 0
    assert db.get(Teacher, teacher.id) is not None
    assert db.scalar(select(Subject).where(Subject.name == "수학")) is None


def test_revert_import_after_manual_edit(client: TestClient, db: Session) -> None:
    batch = upload(client, db, workbook())
    [slot] = db.scalars(select(BaseSlot)).all()
    ok(client.patch(f"{BASE}/{slot.id}", json={"version": 1, "period_number": 2}), 200)
    assert client.post(f"/api/admin/import/{batch}/revert").status_code == 409


def test_permissions(anon: TestClient, teacher_client: TestClient) -> None:
    for method, path in (
        ("GET", LOGS),
        ("GET", LOCKS),
        ("GET", "/api/admin/import"),
        ("POST", "/api/admin/undo"),
        ("POST", "/api/admin/import/1/revert"),
    ):
        assert teacher_client.request(method, path).status_code in (401, 403)
