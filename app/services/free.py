"""공강 교사·빈 특별실 조회."""

import datetime as dt
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.periods import AFTERSCHOOL_PERIODS
from app.models.tables import ChangeScope, ChangeType, Room, Teacher
from app.schemas.free import (
    FreeRoom,
    FreeRoomPeriod,
    FreeRoomsRead,
    FreeTeacher,
    FreeTeacherPeriod,
    FreeTeachersRead,
)
from app.services.schedule import Schedule, load_schedule

# 교사 단위로 이 변경이 걸려 있으면 출장·연수 등으로 자리에 없는 것으로 본다
_AWAY = {ChangeType.cancel, ChangeType.substitute, ChangeType.event}


def _periods(s: Schedule, day: dt.date, period: int | None) -> list[int]:
    if s.is_off(day):
        return []
    regular = range(1, get_settings().max_period + 1)
    numbers = [*regular, *AFTERSCHOOL_PERIODS] if period is None else [period]
    return [n for n in numbers if s.has_period(day, n)]


def _is_away(s: Schedule, day: dt.date, period: int, teacher_id: int) -> bool:
    return any(
        c.scope == ChangeScope.teacher
        and c.teacher_id == teacher_id
        and c.type in _AWAY
        and c.period_number in (None, period)
        for c in s.changes.get(day, ())
    )


def free_teachers(db: Session, day: dt.date, period: int | None = None) -> FreeTeachersRead:
    """수업이 없고 자리를 비우지도 않은 교사. 그날 수업이 적은 교사부터."""
    teachers = list(db.scalars(select(Teacher).order_by(Teacher.name, Teacher.id)))
    return free_in(load_schedule(db, day, day), teachers, day, period)


def free_in(
    s: Schedule, everyone: list[Teacher], day: dt.date, period: int | None = None
) -> FreeTeachersRead:
    """이미 읽어 둔 시간표에서 찾는다. everyone은 이름순"""
    busy: dict[int, set[int]] = defaultdict(set)  # 교사 → 수업 있는 교시
    for cell in s.cells(day):
        if cell.has_lesson:
            for teacher_id in cell.teacher_ids:
                busy[teacher_id].add(cell.period_number)
    teachers = [
        FreeTeacher(id=t.id, name=t.name, subjects=t.subjects or [], day_hours=len(busy[t.id]))
        for t in everyone
    ]
    teachers.sort(key=lambda t: t.day_hours)
    return FreeTeachersRead(
        date=day,
        day_off=s.is_off(day),
        periods=[
            FreeTeacherPeriod(
                period_number=n,
                teachers=[
                    t for t in teachers if n not in busy[t.id] and not _is_away(s, day, n, t.id)
                ],
            )
            for n in _periods(s, day, period)
        ],
    )


def free_rooms(db: Session, day: dt.date, period: int | None = None) -> FreeRoomsRead:
    s = load_schedule(db, day, day)
    used = {(c.period_number, s.room(c)) for c in s.cells(day) if c.has_lesson}
    rooms = [
        FreeRoom(id=r.id, name=r.name)
        for r in db.scalars(select(Room).where(Room.is_special).order_by(Room.name))
    ]
    return FreeRoomsRead(
        date=day,
        day_off=s.is_off(day),
        periods=[
            FreeRoomPeriod(period_number=n, rooms=[r for r in rooms if (n, r.id) not in used])
            for n in _periods(s, day, period)
        ],
    )
