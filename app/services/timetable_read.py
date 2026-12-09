import datetime as dt
from collections import defaultdict
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import (
    Change,
    DaySchedule,
    Group,
    GroupParent,
    Holiday,
    Period,
    PeriodSet,
    Room,
    Subject,
    Teacher,
    Term,
)
from app.schemas.timetable import Lesson, NamedItem, TimetableCell, TimetableDay
from app.services.base_slot import list_slots
from app.services.overlay import Cell, CellStatus, base_cells, resolve_day

Target = Literal["groups", "teachers", "rooms"]
TARGET_MODELS = {"groups": Group, "teachers": Teacher, "rooms": Room}


def mask_teacher(name: str) -> str:
    return name[:1] + "○" + name[2:] if len(name) >= 2 else name


def read_days(
    db: Session,
    target: Target,
    target_id: int,
    start: dt.date,
    end: dt.date,
    *,
    reveal_names: bool,
    max_period: int,
) -> list[TimetableDay]:
    terms = db.scalars(
        select(Term)
        .where(Term.start_date <= end, Term.end_date >= start)
        .order_by(Term.start_date.desc(), Term.id.desc())
    ).all()
    slots = {term.id: list_slots(db, term_id=term.id, start=start, end=end) for term in terms}
    changes = db.scalars(select(Change).where(Change.date.between(start, end))).all()
    holidays = set(db.scalars(select(Holiday.date).where(Holiday.date.between(start, end))))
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
        result = TimetableDay(date=day, cells=[])
        term = next((term for term in terms if term.start_date <= day <= term.end_date), None)
        if term is not None and day not in holidays:
            set_id = day_sets.get(day, defaults.get(term.id))
            permitted = periods.get(set_id, set())
            base = base_cells(slots[term.id], day)
            for cell in resolve_day(day, slots[term.id], changes, parents=parents):
                if cell.status == CellStatus.cancelled or not (
                    1 <= cell.period_number <= max_period and cell.period_number in permitted
                ):
                    continue
                values = lesson(cell)
                matches = (
                    target_id == cell.group_id or target_id in parents[cell.group_id]
                    if target == "groups"
                    else target_id in cell.teacher_ids
                    if target == "teachers"
                    else values.room is not None and target_id == values.room.id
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
