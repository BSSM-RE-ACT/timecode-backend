"""기본 시간표와 변경이 적용된 시간표 비교."""

import datetime as dt

from sqlalchemy.orm import Session

from app.schemas.compare import CellDiff, LessonRead
from app.services.overlay import Cell, CellStatus
from app.services.schedule import Schedule, days_between, load_schedule


def _lesson(s: Schedule, cell: Cell | None) -> LessonRead | None:
    if cell is None or cell.status in (CellStatus.cancelled, CellStatus.event):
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
            before = _lesson(s, base.get((cell.period_number, cell.group_id)))
            after = _lesson(s, cell)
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
