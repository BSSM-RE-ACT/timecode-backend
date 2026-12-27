import datetime as dt
from collections import defaultdict
from collections.abc import Collection
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import (
    Change,
    DaySchedule,
    Group,
    GroupParent,
    Period,
    PeriodSet,
    Room,
    Subject,
    Teacher,
    Term,
)
from app.schemas.timetable import Lesson, NamedItem, TimetableCell, TimetableDay
from app.services.base_slot import list_slots
from app.services.overlay import Cell, base_cells, resolve_day
from app.services.schedule import days_off

Target = Literal["groups", "teachers", "rooms"]
TARGET_MODELS = {"groups": Group, "teachers": Teacher, "rooms": Room}


def mask_teacher(name: str) -> str:
    return name[:1] + "○" + name[2:] if len(name) >= 2 else name


def read_periods(db: Session, day: dt.date, *, last_period: int) -> list[Period]:
    """그 날짜에 적용되는 교시표. 날짜별로 정한 교시표가 없으면 학기의 기본을 쓴다."""
    term_id = db.scalar(
        select(Term.id)
        .where(Term.start_date <= day, Term.end_date >= day)
        .order_by(Term.start_date.desc(), Term.id.desc())
        .limit(1)
    )
    if term_id is None:
        return []
    set_id = db.scalar(select(DaySchedule.period_set_id).where(DaySchedule.date == day))
    if set_id is None:
        # read_days와 같이 이름이 겹치면 나중에 만든 것을 쓴다
        set_id = db.scalar(
            select(PeriodSet.id)
            .where(PeriodSet.name == "기본", PeriodSet.term_id == term_id)
            .order_by(PeriodSet.id.desc())
            .limit(1)
        )
    return list(
        db.scalars(
            select(Period)
            .where(Period.period_set_id == set_id, Period.number.between(1, last_period))
            .order_by(Period.number)
        )
    )


def read_days(
    db: Session,
    target: Target,
    target_ids: Collection[int],
    start: dt.date,
    end: dt.date,
    *,
    reveal_names: bool,
    last_period: int,
) -> list[TimetableDay]:
    """target_ids 중 하나라도 걸리는 수업을 날짜별로."""
    wanted = set(target_ids)
    terms = db.scalars(
        select(Term)
        .where(Term.start_date <= end, Term.end_date >= start)
        .order_by(Term.start_date.desc(), Term.id.desc())
    ).all()
    slots = {term.id: list_slots(db, term_id=term.id, start=start, end=end) for term in terms}
    changes = db.scalars(select(Change).where(Change.date.between(start, end))).all()
    off = days_off(db, start, end)
    day_sets = dict(
        db.execute(
            select(DaySchedule.date, DaySchedule.period_set_id).where(
                DaySchedule.date.between(start, end)
            )
        ).all()
    )
    defaults = dict(
        db.execute(
            select(PeriodSet.term_id, PeriodSet.id)
            .where(PeriodSet.name == "기본", PeriodSet.term_id.in_(slots))
            .order_by(PeriodSet.id)
        ).all()
    )
    set_ids = set(defaults.values()) | set(day_sets.values())
    periods = defaultdict(set)
    for set_id, number in db.execute(
        select(Period.period_set_id, Period.number).where(Period.period_set_id.in_(set_ids))
    ):
        periods[set_id].add(number)

    parents = defaultdict(set)
    for group_id, parent_id in db.execute(
        select(GroupParent.group_id, GroupParent.parent_group_id)
    ):
        parents[group_id].add(parent_id)
    groups = {group.id: group for group in db.scalars(select(Group))}
    subjects = dict(db.execute(select(Subject.id, Subject.name)).all())
    rooms = dict(db.execute(select(Room.id, Room.name)).all())
    teachers = {
        teacher_id: name if reveal_names else mask_teacher(name)
        for teacher_id, name in db.execute(select(Teacher.id, Teacher.name))
    }

    def lesson(cell: Cell) -> Lesson:
        room_id = cell.room_id
        if room_id is None:
            room_id = groups[cell.group_id].home_room_id
        return Lesson(
            subject=NamedItem(id=cell.subject_id, name=subjects[cell.subject_id])
            if cell.subject_id in subjects
            else None,
            teachers=[NamedItem(id=key, name=teachers[key]) for key in cell.teacher_ids],
            room=NamedItem(id=room_id, name=rooms[room_id]) if room_id in rooms else None,
        )

    days = []
    day = start
    while True:
        result = TimetableDay(date=day, holiday=off.get(day), cells=[])
        term = next((term for term in terms if term.start_date <= day <= term.end_date), None)
        if term is not None and day not in off:
            set_id = day_sets.get(day, defaults.get(term.id))
            # 교시표를 아직 등록하지 않은 학기는 교시를 거르지 않는다 (schedule.py와 같은 규칙)
            permitted = None if set_id is None else periods.get(set_id, set())
            base = base_cells(slots[term.id], day)
            for cell in resolve_day(day, slots[term.id], changes, parents=parents):
                if (
                    cell.moved_away
                    or not 1 <= cell.period_number <= last_period
                    or (permitted is not None and cell.period_number not in permitted)
                ):
                    continue
                values = lesson(cell)
                matches = (
                    cell.group_id in wanted or not wanted.isdisjoint(parents[cell.group_id])
                    if target == "groups"
                    else not wanted.isdisjoint(cell.teacher_ids)
                    if target == "teachers"
                    else values.room is not None and values.room.id in wanted
                )
                if matches:
                    previous = base.get((cell.period_number, cell.group_id))
                    result.cells.append(
                        TimetableCell(
                            **values.model_dump(),
                            period_number=cell.period_number,
                            group=NamedItem(id=cell.group_id, name=groups[cell.group_id].name),
                            status=cell.status,
                            changed=bool(cell.change_ids),
                            original=lesson(previous) if previous and cell.change_ids else None,
                        )
                    )
        days.append(result)
        if day == end:
            return days
        day += dt.timedelta(days=1)
