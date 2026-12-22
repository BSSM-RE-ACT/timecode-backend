"""교사별 시수 통계 — 보강을 공평하게 나누기 위한 숫자."""

import datetime as dt
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import ChangeType, Teacher
from app.schemas.stats import HoursRead, TeacherHours
from app.services.schedule import days_between, load_schedule

Hours = dict[int, set[tuple[dt.date, int]]]  # 교사 → {(날짜, 교시)}. 합반이 한 번만 세어진다


def teacher_hours(db: Session, start: dt.date, end: dt.date) -> HoursRead:
    s = load_schedule(db, start, end)
    base, actual, substituted, covered, cancelled = (defaultdict(set) for _ in range(5))

    def add(to: Hours, teacher_ids: tuple[int, ...] | set[int], at: tuple[dt.date, int]) -> None:
        for teacher_id in teacher_ids:
            to[teacher_id].add(at)

    for day in days_between(start, end):
        makeups = {c.id for c in s.changes.get(day, ()) if c.type == ChangeType.substitute}
        for cell in s.base(day).values():
            add(base, cell.teacher_ids, (day, cell.period_number))
        for cell in s.cells(day):
            at = (day, cell.period_number)
            if not cell.has_lesson:
                add(cancelled, cell.base_teacher_ids, at)
                continue
            add(actual, cell.teacher_ids, at)
            if makeups & set(cell.change_ids):
                now, old = set(cell.teacher_ids), set(cell.base_teacher_ids)
                add(substituted, now - old, at)
                add(covered, old - now, at)

    return HoursRead(
        date_from=start,
        date_to=end,
        teachers=[
            TeacherHours(
                teacher_id=t.id,
                name=t.name,
                base=len(base[t.id]),
                actual=len(actual[t.id]),
                substituted=len(substituted[t.id]),
                # 합반 중 일부만 빠졌으면 그 시간에 여전히 수업을 한 것이다
                covered=len(covered[t.id] - actual[t.id]),
                cancelled=len(cancelled[t.id] - actual[t.id]),
            )
            for t in db.scalars(select(Teacher).order_by(Teacher.name, Teacher.id))
        ],
    )
