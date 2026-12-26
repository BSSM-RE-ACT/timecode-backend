"""기본 시간표와 변경이 적용된 시간표 비교."""

import datetime as dt
from collections import defaultdict

from sqlalchemy.orm import Session

from app.schemas.compare import CellDiff, LessonRead, SlotPosition
from app.schemas.timetable import TimetableCell, TimetableDay
from app.services.overlay import Cell, CellStatus
from app.services.schedule import Schedule, days_between, load_schedule
from app.services.timetable_read import Target


def read_lesson(s: Schedule, cell: Cell | None) -> LessonRead | None:
    if cell is None or not cell.has_lesson:
        return None
    return LessonRead(
        subject_id=cell.subject_id, teacher_ids=list(cell.teacher_ids), room_id=s.room(cell)
    )


def compare(
    db: Session,
    start: dt.date,
    end: dt.date,
    *,
    group_id: int | None = None,
    teacher_id: int | None = None,
) -> list[CellDiff]:
    """달라진 칸만 (날짜, 교시, 그룹) 순으로. 공휴일·방학·학기 밖인 날은 건너뛴다."""
    s = load_schedule(db, start, end)
    diffs = []
    for day in days_between(start, end):
        base = s.base(day)
        for cell in s.cells(day):
            if not cell.change_ids or (group_id is not None and not s.in_group(cell, group_id)):
                continue
            before = read_lesson(s, base.get((cell.period_number, cell.group_id)))
            after = read_lesson(s, cell)
            if before == after:
                continue
            # 원래 맡던 교사와 새로 맡은 교사 모두에게 보인다
            if teacher_id is not None and not any(
                teacher_id in x.teacher_ids for x in (before, after) if x is not None
            ):
                continue
            diffs.append(
                CellDiff(
                    date=day,
                    period_number=cell.period_number,
                    group_id=cell.group_id,
                    status=cell.status,
                    before=before,
                    after=after,
                    change_ids=list(cell.change_ids),
                    memo=cell.memo,
                )
            )
    return diffs


def _content(cell: TimetableCell, target: Target, same_target: bool) -> tuple[object, ...]:
    """견줄 내용. 다른 대상끼리는 늘 다를 수밖에 없는 값(교실, 대상 자신)을 뺀다."""
    subject = cell.subject and cell.subject.id
    teachers = tuple(sorted(t.id for t in cell.teachers))
    if same_target:
        return cell.status, subject, teachers, cell.group.id, cell.room and cell.room.id
    return (
        cell.status in (CellStatus.cancelled, CellStatus.event),
        subject,
        () if target == "teachers" else teachers,
        0 if target == "groups" else cell.group.id,
    )


def different_slots(
    left: tuple[Target, int, list[TimetableDay]], right: tuple[Target, int, list[TimetableDay]]
) -> list[SlotPosition]:
    """요일·교시가 같은 칸끼리 견줘 다른 자리만 (요일, 교시) 순으로."""
    same_target = left[:2] == right[:2]

    def slots(
        side: tuple[Target, int, list[TimetableDay]],
    ) -> dict[tuple[int, int], set[tuple[object, ...]]]:
        target, _, days = side
        found = defaultdict(set)
        for day in days:
            for cell in day.cells:
                key = (day.date.isoweekday(), cell.period_number)
                found[key].add(_content(cell, target, same_target))
        return found

    a, b = slots(left), slots(right)
    return [
        SlotPosition(weekday=weekday, period_number=period)
        for weekday, period in sorted(a.keys() | b.keys())
        if a.get((weekday, period)) != b.get((weekday, period))
    ]
