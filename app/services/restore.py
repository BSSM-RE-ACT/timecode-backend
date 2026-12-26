"""이력(change_logs)에 적힌 내용으로 한 항목을 되돌려 놓는다. 무엇을 되돌릴지는 history.py."""

import datetime as dt
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic_core import to_jsonable_python
from sqlalchemy import Enum, Table, delete, insert, select, update
from sqlalchemy.orm import Session

from app.models.tables import (
    BaseSlot,
    Change,
    ChangeLog,
    DaySchedule,
    Group,
    GroupParent,
    Holiday,
    Period,
    PeriodSet,
    Room,
    Roster,
    SlotGroup,
    SlotLock,
    SlotTeacher,
    Subject,
    Teacher,
    Term,
    WriteSource,
)
from app.services.common import write_log

Row = dict[str, Any]

# 이력의 entity → 표. 기준 데이터는 표 이름을 그대로 쓴다
TABLES: dict[str, Table] = {
    "change": Change.__table__,  # type: ignore[dict-item]
    "base_slot": BaseSlot.__table__,  # type: ignore[dict-item]
    "slot_lock": SlotLock.__table__,  # type: ignore[dict-item]
    "holiday": Holiday.__table__,  # type: ignore[dict-item]
    "day_schedule": DaySchedule.__table__,  # type: ignore[dict-item]
    **{
        m.__tablename__: m.__table__  # type: ignore[misc]
        for m in (Term, PeriodSet, Period, Subject, Room, Roster, Teacher, Group)
    },
}
DAYS = ("holiday", "day_schedule")  # 날짜가 키인 표. entity_id는 20270301 같은 숫자
PARENTS = GroupParent.__tablename__
_LINKS = {
    "group_ids": (SlotGroup, SlotGroup.group_id),
    "teacher_ids": (SlotTeacher, SlotTeacher.teacher_id),
}
# 내용이 아니라서 비교하지도 되돌리지도 않는 값. user_id는 첫 로그인 때 이력 없이 채워진다
_NOT_CONTENT = {"id", "version", "created_at", "updated_at", "user_id"}


class StaleError(Exception):
    """이력에 적힌 결과가 지금 상태와 다르다 (그 뒤에 다시 수정됨)."""


def day_id(day: dt.date) -> int:
    return int(day.strftime("%Y%m%d"))


def _key(entity: str, entity_id: int) -> Row:
    if entity in DAYS:
        return {"date": dt.date.fromisoformat(str(entity_id))}
    return {"id": entity_id}


def _parse(table: Table, name: str, value: Any) -> Any:
    """JSON으로 적힌 값을 컬럼 타입으로."""
    if not isinstance(value, str):
        return value
    kind = table.c[name].type
    if isinstance(kind, Enum):
        assert kind.enum_class is not None
        return kind.enum_class(value)
    python_type = kind.python_type
    if python_type in (dt.date, dt.time, dt.datetime):
        return python_type.fromisoformat(value)
    return uuid.UUID(value) if python_type is uuid.UUID else value


def _values(table: Table, snapshot: Mapping[str, Any]) -> Row:
    return {k: _parse(table, k, v) for k, v in snapshot.items() if k in table.c}


def read_all(
    db: Session, keys: Iterable[tuple[str, int]], *, lock: bool = False
) -> dict[tuple[str, int], Row]:
    """(entity, id) → 지금 저장된 내용. 없는 항목은 빠진다."""
    ids: dict[str, set[int]] = defaultdict(set)
    for entity, entity_id in keys:
        ids[entity].add(entity_id)
    found: dict[tuple[str, int], Row] = {}
    for entity, wanted in ids.items():
        if entity == PARENTS:
            for i in wanted:
                q = select(GroupParent.parent_group_id).where(GroupParent.group_id == i)
                found[entity, i] = {"parent_group_ids": sorted(db.scalars(q))}
            continue
        table = TABLES[entity]
        by_day = entity in DAYS
        column = table.c.date if by_day else table.c.id
        rows = select(table).where(
            column.in_([v for i in wanted for v in _key(entity, i).values()])
        )
        for row in db.execute(rows.with_for_update() if lock else rows).mappings():
            found[entity, day_id(row["date"]) if by_day else row["id"]] = dict(row)
        if entity == "base_slot":
            for key, (model, link) in _LINKS.items():
                for i in wanted:
                    if (entity, i) in found:
                        found[entity, i][key] = []
                links = select(model.slot_id, link).where(model.slot_id.in_(wanted))
                for slot_id, value in db.execute(links.order_by(link)):
                    found[entity, slot_id][key].append(value)
    return found


def same(entity: str, snapshot: Row | None, row: Row | None) -> bool:
    """이력에 적힌 내용이 지금과 같은지. 이력에 없는 값은 보지 않는다."""
    if snapshot is None or row is None:
        return snapshot is None and row is None
    if entity == PARENTS:
        return sorted(snapshot["parent_group_ids"]) == row["parent_group_ids"]
    expected = _values(TABLES[entity], snapshot)
    expected |= {k: sorted(snapshot[k]) for k in _LINKS if k in snapshot}
    return all(row[k] == v for k, v in expected.items() if k not in _NOT_CONTENT)


def _last_version(db: Session, entity: str, entity_id: int) -> int:
    logs = db.execute(
        select(ChangeLog.before, ChangeLog.after).where(
            ChangeLog.entity == entity, ChangeLog.entity_id == entity_id
        )
    )
    return max((x.get("version", 1) for log in logs for x in log if x), default=1)


def _write(db: Session, entity: str, entity_id: int, row: Row | None, target: Row | None) -> None:
    if entity == PARENTS:
        db.execute(delete(GroupParent).where(GroupParent.group_id == entity_id))
        for parent_id in (target or {}).get("parent_group_ids", []):
            db.execute(insert(GroupParent).values(group_id=entity_id, parent_group_id=parent_id))
        return
    table = TABLES[entity]
    [(name, value)] = _key(entity, entity_id).items()
    here = table.c[name] == value
    if entity == "base_slot":
        for model, _ in _LINKS.values():
            db.execute(delete(model).where(model.slot_id == entity_id))
    if target is None:
        db.execute(delete(table).where(here))
        return

    values = _values(table, target)
    if row is None:
        # id와 등록 시각까지 그대로 살린다. version은 지우기 전에 쓰던 값과 겹치지 않게 올린다
        values = {k: v for k, v in values.items() if k != "updated_at"} | {name: value}
        if "version" in table.c:
            values["version"] = _last_version(db, entity, entity_id) + 1
        db.execute(insert(table).values(values))
    else:
        values = {k: v for k, v in values.items() if k not in _NOT_CONTENT}
        if "version" in table.c:
            values["version"] = row["version"] + 1
        db.execute(update(table).where(here).values(values))
    if entity == "base_slot":
        for key, (model, column) in _LINKS.items():
            for value in target[key]:
                db.execute(insert(model).values({"slot_id": entity_id, column.key: value}))


def restore(
    db: Session,
    entity: str,
    entity_id: int,
    *,
    expected: Row | None,
    target: Row | None,
    user_id: int,
    source: WriteSource = WriteSource.web,
    batch_id: int | None = None,
) -> None:
    """지금 내용이 expected와 같으면 target으로 바꾸고 이력을 남긴다."""
    key = (entity, entity_id)
    row = read_all(db, [key], lock=True).get(key)
    if not same(entity, expected, row):
        raise StaleError
    _write(db, entity, entity_id, row, target)
    after = read_all(db, [key]).get(key)
    write_log(
        db,
        entity=entity,
        entity_id=entity_id,
        action="create" if row is None else "delete" if after is None else "update",
        user_id=user_id,
        before=to_jsonable_python(row),
        after=to_jsonable_python(after),
        source=source,
        batch_id=batch_id,
    )
