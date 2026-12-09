"""기본 시간표(BaseSlot) CRUD. 합반(slot_groups)·팀티칭(slot_teachers)도 함께 다룬다."""

import datetime as dt
from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.tables import BaseSlot, SlotGroup, SlotTeacher
from app.schemas.base_slot import BaseSlotCreate, BaseSlotRead, BaseSlotUpdate
from app.services.common import ConflictError, InvalidError, NotFoundError, flush, write_log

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
    slot = db.get(BaseSlot, slot_id, with_for_update=lock)
    if slot is None:
        raise NotFoundError("기본 시간표 칸을 찾을 수 없습니다")
    return slot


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


def create_slot(db: Session, data: BaseSlotCreate, user_id: int) -> BaseSlotRead:
    slot = BaseSlot(**data.model_dump(exclude=_LINK_FIELDS))
    _check(slot)
    db.add(slot)
    flush(db)
    _set_links(db, slot.id, data.group_ids, data.teacher_ids)
    flush(db)
    after = _to_read(db, [slot])[0]
    write_log(db, entity=ENTITY, entity_id=slot.id, action="create", user_id=user_id, after=after)
    flush(db, commit=True)
    return after


def update_slot(db: Session, slot_id: int, data: BaseSlotUpdate, user_id: int) -> BaseSlotRead:
    slot = _get(db, slot_id, lock=True)
    if slot.version != data.version:
        raise ConflictError("다른 사람이 먼저 수정했습니다. 새로고침 후 다시 시도하세요")
    before = _to_read(db, [slot])[0]

    for key, value in data.model_dump(
        exclude_unset=True, exclude={"version", *_LINK_FIELDS}
    ).items():
        setattr(slot, key, value)
    _check(slot)
    slot.version += 1
    _set_links(db, slot.id, data.group_ids, data.teacher_ids)
    flush(db)

    after = _to_read(db, [slot])[0]
    write_log(
        db,
        entity=ENTITY,
        entity_id=slot.id,
        action="update",
        user_id=user_id,
        before=before,
        after=after,
    )
    flush(db, commit=True)
    return after


def delete_slot(db: Session, slot_id: int, user_id: int) -> None:
    slot = _get(db, slot_id, lock=True)
    before = _to_read(db, [slot])[0]
    db.execute(delete(SlotGroup).where(SlotGroup.slot_id == slot_id))
    db.execute(delete(SlotTeacher).where(SlotTeacher.slot_id == slot_id))
    db.delete(slot)
    write_log(db, entity=ENTITY, entity_id=slot_id, action="delete", user_id=user_id, before=before)
    flush(db, commit=True)
