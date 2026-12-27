"""교사별 시수 통계 — 보강을 공평하게 나누기 위한 숫자."""

import datetime as dt
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.periods import is_afterschool
from app.models.tables import Change, ChangeType, Teacher
from app.schemas.stats import HoursRead, TeacherHours
from app.services.schedule import days_between, load_schedule

Hours = dict[int, set[tuple[dt.date, int]]]  # 교사 → {(날짜, 교시)}. 합반이 한 번만 세어진다


def _is_move(c: Change) -> bool:
    """수업을 옮기기만 하는 변경. 드래그로 빈 칸에 옮기면 원래 칸은 짝이 있는 휴강이 된다."""
    return c.type in (ChangeType.swap, ChangeType.room) or (
        c.type == ChangeType.cancel and c.swap_pair_id is not None
    )


def teacher_hours(db: Session, start: dt.date, end: dt.date) -> HoursRead:
    s = load_schedule(db, start, end)
    base, actual, substituted, covered, cancelled, afterschool = (
        defaultdict(set) for _ in range(6)
    )

    def add(to: Hours, teacher_ids: tuple[int, ...] | set[int], at: tuple[dt.date, int]) -> None:
        for teacher_id in teacher_ids:
            to[teacher_id].add(at)

    for day in days_between(start, end):
        changes = s.changes.get(day, [])
        makeups = {c.id for c in changes if c.type == ChangeType.substitute}
        # 교체까지만 반영했을 때 맡는 교사. 보강·휴강은 원래 담당이 아니라 이 교사를 기준으로 센다
        planned = {
            (c.period_number, c.group_id): set(c.teacher_ids)
            for c in s.cells(day, [c for c in changes if _is_move(c)])
            if c.has_lesson
        }
        for cell in s.base(day).values():
            if is_afterschool(cell.period_number):
                continue
            add(base, cell.teacher_ids, (day, cell.period_number))
        for cell in s.cells(day):
            at = (day, cell.period_number)
            if is_afterschool(cell.period_number):
                if cell.has_lesson:
                    add(afterschool, cell.teacher_ids, at)
                continue
            old = planned.get((cell.period_number, cell.group_id), set())
            if not cell.has_lesson:
                add(cancelled, old, at)
                continue
            add(actual, cell.teacher_ids, at)
            if makeups & set(cell.change_ids):
                now = set(cell.teacher_ids)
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
                afterschool=len(afterschool[t.id]),
            )
            for t in db.scalars(select(Teacher).order_by(Teacher.name, Teacher.id))
        ],
    )
