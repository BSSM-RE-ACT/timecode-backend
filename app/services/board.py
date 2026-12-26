"""3단 보기 — 교사·학급·교실 시간표를 한 화면에 그리기 위한 한 주치 데이터."""

import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import Group, GroupType, Room, Subject, Teacher
from app.schemas.board import (
    BoardCell,
    BoardDay,
    BoardGroup,
    BoardRead,
    BoardRoom,
    BoardSubject,
    BoardTeacher,
)
from app.services.compare import read_lesson
from app.services.conflict import find_lock
from app.services.schedule import Schedule, days_between, load_schedule


def _day(s: Schedule, day: dt.date) -> BoardDay:
    base = s.base(day)
    cells = []
    for cell in s.cells(day):
        old = base.get((cell.period_number, cell.group_id))
        cells.append(
            BoardCell(
                period_number=cell.period_number,
                group_id=cell.group_id,
                subject_id=cell.subject_id,
                teacher_ids=list(cell.teacher_ids),
                room_id=s.room(cell),
                status=cell.status,
                base=read_lesson(s, old),
                locked=find_lock(s, day, cell, old) is not None,
                change_ids=list(cell.change_ids),
                memo=cell.memo,
                version=s.version(day, cell),
            )
        )
    return BoardDay(date=day, day_off=s.is_off(day), cells=cells)


def read_board(db: Session, monday: dt.date) -> BoardRead:
    """월~금 5일치."""
    friday = monday + dt.timedelta(days=4)
    s = load_schedule(db, monday, friday)
    days = [_day(s, day) for day in days_between(monday, friday)]
    # 지난 학기 강좌까지 줄줄이 나오지 않게, 방과후 강좌는 그 주에 수업이 있는 것만
    open_ids = {cell.group_id for day in days for cell in day.cells}
    return BoardRead(
        teachers=[
            BoardTeacher(id=t.id, name=t.name)
            for t in db.scalars(select(Teacher).order_by(Teacher.name, Teacher.id))
        ],
        groups=[
            BoardGroup(
                id=g.id,
                code=g.code,
                name=g.name,
                type=g.type,
                grade=g.grade,
                parent_ids=sorted(s.parents.get(g.id, ())),
            )
            for g in db.scalars(select(Group).order_by(Group.grade, Group.code))
            if g.type != GroupType.afterschool or g.id in open_ids
        ],
        rooms=[
            BoardRoom(id=r.id, name=r.name, is_special=r.is_special)
            for r in db.scalars(select(Room).order_by(Room.name))
        ],
        subjects=[
            BoardSubject(id=x.id, name=x.name)
            for x in db.scalars(select(Subject).order_by(Subject.name))
        ],
        days=days,
    )
