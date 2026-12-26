"""기본 시간표(BaseSlot) CRUD. 합반(slot_groups)·팀티칭(slot_teachers)도 함께 다룬다."""

import datetime as dt
from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.tables import BaseSlot, Group, GroupType, SlotGroup, SlotTeacher
from app.schemas.base_slot import BaseSlotCreate, BaseSlotRead, BaseSlotUpdate
from app.services.common import (
    ConflictError,
    InvalidError,
    NotFoundError,
    begin_op,
    flush,
    write_log,
)

ENTITY = "base_slot"
_LINK_FIELDS = {"group_ids", "teacher_ids"}


def _to_read(db: Session, slots: Sequence[BaseSlot]) -> list[BaseSlotRead]:
    ids = [s.id for s in slots]
    groups: dict[int, list[int]] = defaultdict(list)
    teachers: dict[int, list[int]] = defaultdict(list)
    if ids:
        rows = db.execute(
            select(SlotGroup.slot_id, SlotGroup.group_id)
            .where(SlotGroup.slot_id.in_(ids))
            .order_by(SlotGroup.group_id)
        )
        for slot_id, group_id in rows:
            groups[slot_id].append(group_id)
        rows = db.execute(
            select(SlotTeacher.slot_id, SlotTeacher.teacher_id)
            .where(SlotTeacher.slot_id.in_(ids))
            .order_by(SlotTeacher.teacher_id)
        )
        for slot_id, teacher_id in rows:
            teachers[slot_id].append(teacher_id)

    cols = [c.key for c in BaseSlot.__table__.columns]
    return [
        BaseSlotRead.model_validate(
            {
                **{c: getattr(s, c) for c in cols},
                "group_ids": groups[s.id],
                "teacher_ids": teachers[s.id],
            }
        )
        for s in slots
    ]


def _set_links(
    db: Session, slot_id: int, group_ids: list[int] | None, teacher_ids: list[int] | None
) -> None:
    if group_ids is not None:
        db.execute(delete(SlotGroup).where(SlotGroup.slot_id == slot_id))
        db.add_all(SlotGroup(slot_id=slot_id, group_id=g) for g in sorted(set(group_ids)))
    if teacher_ids is not None:
        db.execute(delete(SlotTeacher).where(SlotTeacher.slot_id == slot_id))
        db.add_all(SlotTeacher(slot_id=slot_id, teacher_id=t) for t in sorted(set(teacher_ids)))


def _check(slot: BaseSlot) -> None:
    if slot.effective_to and slot.effective_to < slot.effective_from:
        raise InvalidError("effective_to는 effective_from 이후여야 합니다")


def _get(db: Session, slot_id: int, *, lock: bool = False) -> BaseSlot:
    slot = db.get(BaseSlot, slot_id, with_for_update=lock, populate_existing=lock)
    if slot is None:
        raise NotFoundError("기본 시간표 칸을 찾을 수 없습니다")
    return slot


def _regular_only(db: Session, group_ids: list[int]) -> None:
    """방과후 강좌는 두 교시를 함께 저장해야 해서 칸 단위로 고치지 못하게 한다."""
    found = db.scalar(
        select(Group.id)
        .where(Group.id.in_(group_ids), Group.type == GroupType.afterschool)
        .limit(1)
    )
    if found is not None:
        raise InvalidError("방과후 강좌는 방과후 화면에서 수정하세요")


def list_slots(
    db: Session,
    *,
    term_id: int | None = None,
    weekday: int | None = None,
    group_id: int | None = None,
    teacher_id: int | None = None,
    start: dt.date | None = None,
    end: dt.date | None = None,
) -> list[BaseSlotRead]:
    q = select(BaseSlot).order_by(BaseSlot.weekday, BaseSlot.period_number, BaseSlot.id)
    if term_id is not None:
        q = q.where(BaseSlot.term_id == term_id)
    if start is not None:
        q = q.where(BaseSlot.effective_to.is_(None) | (BaseSlot.effective_to >= start))
    if end is not None:
        q = q.where(BaseSlot.effective_from <= end)
    if weekday is not None:
        q = q.where(BaseSlot.weekday == weekday)
    if group_id is not None:
        q = q.where(
            BaseSlot.id.in_(select(SlotGroup.slot_id).where(SlotGroup.group_id == group_id))
        )
    if teacher_id is not None:
        q = q.where(
            BaseSlot.id.in_(select(SlotTeacher.slot_id).where(SlotTeacher.teacher_id == teacher_id))
        )
    return _to_read(db, db.scalars(q).all())


def get_slot(db: Session, slot_id: int) -> BaseSlotRead:
    return _to_read(db, [_get(db, slot_id)])[0]


def _save(
    db: Session,
    *,
    before: BaseSlotRead | None,
    after: BaseSlotCreate | None,
    write: Callable[[], BaseSlotRead | None],
    user_id: int,
) -> BaseSlotRead | None:
    """write를 실행하고, 앞으로의 시간표에 새 충돌이 생기지 않으면 이력과 함께 저장한다."""
    # guard → conflict → schedule이 이 모듈의 list_slots를 쓴다
    from app.services.guard import compare, reject, slot_days, split, take

    days = slot_days(db, [s for s in (before, after) if s is not None])
    snapshot = take(db, days)
    saved = write()
    flush(db)
    conflicts, _ = split(db, compare(snapshot, take(db, days), locks=False))
    reject(db, conflicts)
    slot = saved or before
    assert slot is not None
    begin_op(db, user_id)
    write_log(
        db,
        entity=ENTITY,
        entity_id=slot.id,
        action="create" if before is None else "delete" if saved is None else "update",
        user_id=user_id,
        before=before,
        after=saved,
    )
    flush(db, commit=True)
    return saved


def _open(db: Session, slot_id: int, version: int | None) -> tuple[BaseSlot, BaseSlotRead]:
    from app.services.guard import lock_base

    lock_base(db)
    slot = _get(db, slot_id, lock=True)
    if version not in (None, slot.version):
        raise ConflictError("다른 사람이 먼저 수정했습니다. 새로고침 후 다시 시도하세요")
    return slot, _to_read(db, [slot])[0]


def create_slot(db: Session, data: BaseSlotCreate, user_id: int) -> BaseSlotRead:
    from app.services.guard import lock_base

    lock_base(db)
    slot = BaseSlot(**data.model_dump(exclude=_LINK_FIELDS))
    _check(slot)
    _regular_only(db, data.group_ids)

    def write() -> BaseSlotRead:
        db.add(slot)
        flush(db)
        _set_links(db, slot.id, data.group_ids, data.teacher_ids)
        flush(db)
        return _to_read(db, [slot])[0]

    created = _save(db, before=None, after=data, write=write, user_id=user_id)
    assert created is not None
    return created


def update_slot(db: Session, slot_id: int, data: BaseSlotUpdate, user_id: int) -> BaseSlotRead:
    slot, before = _open(db, slot_id, data.version)
    _regular_only(db, before.group_ids + (data.group_ids or []))
    values = data.model_dump(exclude_unset=True, exclude={"version", *_LINK_FIELDS})
    if any(v is None and k not in ("room_id", "effective_to") for k, v in values.items()):
        raise InvalidError("필수 값이 비어 있습니다")

    def write() -> BaseSlotRead:
        for key, value in values.items():
            setattr(slot, key, value)
        _check(slot)
        slot.version += 1
        _set_links(db, slot.id, data.group_ids, data.teacher_ids)
        flush(db)
        return _to_read(db, [slot])[0]

    after = before.model_copy(update=values)
    updated = _save(db, before=before, after=after, write=write, user_id=user_id)
    assert updated is not None
    return updated


def delete_slot(db: Session, slot_id: int, user_id: int, version: int | None = None) -> None:
    slot, before = _open(db, slot_id, version)
    _regular_only(db, before.group_ids)

    def write() -> None:
        db.execute(delete(SlotGroup).where(SlotGroup.slot_id == slot_id))
        db.execute(delete(SlotTeacher).where(SlotTeacher.slot_id == slot_id))
        db.delete(slot)

    _save(db, before=before, after=None, write=write, user_id=user_id)


# ---------- 방과후 강좌용: 커밋은 호출한 쪽에서 ----------
def save_slot(
    db: Session,
    old: BaseSlotRead | None,
    values: dict[str, Any],
    group_ids: list[int],
    teacher_ids: list[int],
    user_id: int,
) -> None:
    """old가 있으면 고쳐 쓰고 없으면 만든다. 내용이 같으면 아무것도 하지 않는다."""
    if old is None:
        slot = BaseSlot(**values)
        db.add(slot)
    else:
        same_links = (old.group_ids, old.teacher_ids) == (
            sorted(set(group_ids)),
            sorted(set(teacher_ids)),
        )
        if same_links and all(getattr(old, k) == v for k, v in values.items()):
            return
        slot = _get(db, old.id, lock=True)
        for key, value in values.items():
            setattr(slot, key, value)
        slot.version += 1
    flush(db)
    _set_links(db, slot.id, group_ids, teacher_ids)
    flush(db)
    write_log(
        db,
        entity=ENTITY,
        entity_id=slot.id,
        action="update" if old else "create",
        user_id=user_id,
        before=old,
        after=_to_read(db, [slot])[0],
    )


def remove_slot(db: Session, old: BaseSlotRead, user_id: int) -> None:
    db.execute(delete(SlotGroup).where(SlotGroup.slot_id == old.id))
    db.execute(delete(SlotTeacher).where(SlotTeacher.slot_id == old.id))
    db.execute(delete(BaseSlot).where(BaseSlot.id == old.id))
    write_log(db, entity=ENTITY, entity_id=old.id, action="delete", user_id=user_id, before=old)
