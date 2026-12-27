"""새 학기 시간표 저장 — 고른 학급의 정규 수업을 시작일부터 통째로 바꾼다.

수백 칸이 한꺼번에 바뀌므로 엑셀 업로드와 같은 묶음(ImportBatch)으로 남겨 한 번에 되돌린다.
"""

import datetime as dt
from collections.abc import Iterable, Sequence

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.periods import is_afterschool
from app.models.tables import (
    BaseSlot,
    Group,
    GroupType,
    ImportBatch,
    SlotGroup,
    SlotTeacher,
    Term,
    WriteSource,
)
from app.schemas.base_slot import BaseSlotCreate, BaseSlotRead, PlanLesson, PlanSaved, PlanWrite
from app.services.base_slot import ENTITY, list_slots, to_read
from app.services.common import ConflictError, InvalidError, NotFoundError, flush, write_log
from app.services.guard import compare, lock_base, reject, slot_days, split, take

SHEET = "시간표 짜기"
_WEEKDAYS = " 월화수목금"


def find_repeat(lessons: Iterable[PlanLesson]) -> tuple[int, int, int] | None:
    """한 학급이 같은 시간에 수업을 두 번 받으면 (학급, 요일, 교시).

    하루 시간표는 학급·교시마다 한 칸이라, 겹치면 충돌로 보이지 않고 하나가 사라진다.
    """
    seen: set[tuple[int, int, int]] = set()
    for lesson in lessons:
        for group_id in set(lesson.group_ids):
            key = (group_id, lesson.weekday, lesson.period_number)
            if key in seen:
                return key
            seen.add(key)
    return None


def replaced_slots(
    slots: Iterable[BaseSlotRead], group_ids: set[int], start: dt.date
) -> list[BaseSlotRead]:
    """start부터 새 시간표로 바뀌는 정규 칸."""
    return [
        s
        for s in slots
        if not is_afterschool(s.period_number)
        and (s.effective_to is None or s.effective_to >= start)
        and group_ids & set(s.group_ids)
    ]


def _check(db: Session, data: PlanWrite) -> dict[int, str]:
    """학급 id → 코드. 잘못된 요청이면 저장하기 전에 알려 준다."""
    term = db.get(Term, data.term_id)
    if term is None:
        raise NotFoundError("학기를 찾을 수 없습니다")
    if not term.start_date <= data.effective_from <= term.end_date:
        raise InvalidError("시작일이 학기 안에 있어야 합니다")
    if data.effective_from < dt.date.today():
        raise InvalidError("지난 날짜부터는 바꿀 수 없습니다")

    wanted = set(data.group_ids)
    codes = {
        i: code
        for i, code in db.execute(
            select(Group.id, Group.code).where(Group.id.in_(wanted), Group.type == GroupType.class_)
        )
    }
    if codes.keys() != wanted:
        raise InvalidError("없는 학급이거나 학급이 아닌 그룹이 있습니다")
    if any(not set(x.group_ids) <= wanted for x in data.lessons):
        raise InvalidError("바꿀 학급에 없는 학급의 수업이 있습니다")
    repeat = find_repeat(data.lessons)
    if repeat is not None:
        group_id, weekday, period = repeat
        raise InvalidError(
            f"{codes[group_id]} {_WEEKDAYS[weekday]}요일 {period}교시에 수업이 두 개 있습니다"
        )
    return codes


def _remove(db: Session, old: Sequence[BaseSlotRead], start: dt.date) -> dict[int, BaseSlotRead]:
    """start 전부터 쓰던 칸은 전날까지로 끝내고, 나머지는 지운다. 끝낸 칸의 새 내용을 돌려준다."""
    ended = [s.id for s in old if s.effective_from < start]
    gone = [s.id for s in old if s.effective_from >= start]
    slots = db.scalars(select(BaseSlot).where(BaseSlot.id.in_(ended)).with_for_update()).all()
    for slot in slots:
        slot.effective_to = start - dt.timedelta(days=1)
        slot.version += 1
    for model, column in (
        (SlotGroup, SlotGroup.slot_id),
        (SlotTeacher, SlotTeacher.slot_id),
        (BaseSlot, BaseSlot.id),
    ):
        db.execute(delete(model).where(column.in_(gone)))
    flush(db)
    return {s.id: s for s in to_read(db, slots)}


def _add(db: Session, data: PlanWrite) -> list[BaseSlotRead]:
    slots = [
        BaseSlot(
            term_id=data.term_id,
            effective_from=data.effective_from,
            **x.model_dump(exclude={"group_ids", "teacher_ids"}),
        )
        for x in data.lessons
    ]
    db.add_all(slots)
    flush(db)
    for slot, lesson in zip(slots, data.lessons, strict=True):
        db.add_all(SlotGroup(slot_id=slot.id, group_id=g) for g in set(lesson.group_ids))
        db.add_all(SlotTeacher(slot_id=slot.id, teacher_id=t) for t in set(lesson.teacher_ids))
    flush(db)
    return to_read(db, slots)


def save_plan(db: Session, data: PlanWrite, user_id: int) -> PlanSaved:
    lock_base(db)
    codes = _check(db, data)
    old = replaced_slots(
        list_slots(db, term_id=data.term_id), set(data.group_ids), data.effective_from
    )
    if {(s.id, s.version) for s in old} != {(r.id, r.version) for r in data.replaces}:
        raise ConflictError("그사이 기본 시간표가 바뀌었습니다. 다시 확인하고 저장하세요")
    if any(not set(s.group_ids) <= codes.keys() for s in old):
        raise ConflictError(
            "이번에 바꾸지 않는 학급과 합반인 수업이 있습니다. 그 학급도 함께 넣으세요"
        )

    planned = [
        BaseSlotCreate(term_id=data.term_id, effective_from=data.effective_from, **x.model_dump())
        for x in data.lessons
    ]
    days = {d for d in slot_days(db, [*old, *planned]) if d >= data.effective_from}
    before = take(db, days)
    ended = _remove(db, old, data.effective_from)
    created = _add(db, data)
    conflicts, _ = split(db, compare(before, take(db, days), locks=False))
    reject(db, conflicts)

    batch = ImportBatch(
        user_id=user_id,
        source=WriteSource.web,
        sheets=[SHEET],
        row_counts={SHEET: len(created)},
        committed_at=dt.datetime.now(dt.UTC),
    )
    db.add(batch)
    flush(db)
    batch_id = batch.id
    # 되돌릴 때는 거꾸로 하므로 새 칸을 지운 뒤 옛 칸이 살아난다
    for slot in old:
        after = ended.get(slot.id)
        write_log(
            db,
            entity=ENTITY,
            entity_id=slot.id,
            action="update" if after else "delete",
            user_id=user_id,
            before=slot,
            after=after,
            batch_id=batch_id,
        )
    for slot in created:
        write_log(
            db,
            entity=ENTITY,
            entity_id=slot.id,
            action="create",
            user_id=user_id,
            after=slot,
            batch_id=batch_id,
        )
    flush(db, commit=True)
    return PlanSaved(batch_id=batch_id, created=len(created), replaced=len(old))
