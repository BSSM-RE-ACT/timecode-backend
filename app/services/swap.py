"""드래그 교체 — 그날 시간표에서 한 칸을 다른 칸에 끌어다 놓는다."""

import uuid

from sqlalchemy.orm import Session

from app.models.tables import ChangeScope, ChangeType
from app.schemas.change import CellRef, ChangeBatchRead, ChangeCreate
from app.services.change import create_changes, lock_days
from app.services.common import ConflictError, InvalidError
from app.services.overlay import Cell, CellStatus
from app.services.schedule import Schedule, load_schedule

Lesson = tuple[int | None, tuple[int, ...], int | None]  # 과목, 교사들, 교실


def _find(db: Session, ref: CellRef) -> tuple[Schedule, Cell | None]:
    s = load_schedule(db, ref.date, ref.date)
    cells = (
        c
        for c in s.cells(ref.date)
        if (c.period_number, c.group_id) == (ref.period_number, ref.group_id)
    )
    return s, next(cells, None)


def _moved(s: Schedule, cell: Cell, to: CellRef, old: Cell | None) -> Lesson:
    """cell의 수업을 to로 옮겼을 때의 내용. 홈교실 수업이면 옮긴 반의 홈교실을 쓴다."""
    if cell.subject_id is None or len(cell.teacher_ids) != 1:
        raise InvalidError("교사가 한 명인 수업만 끌어서 바꿀 수 있습니다")
    home = s.home_rooms.get(cell.group_id)
    room = s.room(cell)
    if room == home:
        room = s.home_rooms.get(to.group_id)
    if room is None and old is not None and old.room_id is not None:
        raise InvalidError("홈교실이 등록되지 않은 반이라 교실을 정할 수 없습니다")
    return cell.subject_id, cell.teacher_ids, room


def _change(to: CellRef, lesson: Lesson, pair: uuid.UUID, memo: str | None) -> ChangeCreate:
    subject_id, teacher_ids, room_id = lesson
    return ChangeCreate(
        date=to.date,
        period_number=to.period_number,
        scope=ChangeScope.group,
        group_id=to.group_id,
        type=ChangeType.swap,
        subject_id=subject_id,
        new_teacher_id=teacher_ids[0],
        room_id=room_id,
        swap_pair_id=pair,
        memo=memo,
    )


def swap_cells(
    db: Session, source: CellRef, target: CellRef, memo: str | None, user_id: int
) -> ChangeBatchRead:
    """두 칸의 수업을 맞바꾼다. target이 비어 있거나 휴강이면 그 자리로 옮긴다."""
    if source == target:
        raise InvalidError("같은 칸으로는 옮길 수 없습니다")
    lock_days(db, {source.date, target.date})
    s_from, a = _find(db, source)
    s_to, b = _find(db, target)
    if a is None or not a.has_lesson:
        raise InvalidError("옮길 수업이 없습니다")
    if s_to.is_off(target.date):
        raise InvalidError("공휴일·방학이거나 학기 중이 아닌 날로는 옮길 수 없습니다")
    if not s_to.has_period(target.date, target.period_number):
        raise InvalidError("그날 교시표에 없는 교시로는 옮길 수 없습니다")
    if b is not None and b.status == CellStatus.event:
        raise InvalidError("행사가 있는 칸으로는 옮길 수 없습니다")

    pair = uuid.uuid4()
    to_lesson = _moved(s_from, a, target, b)
    from_lesson = None
    if b is not None and b.has_lesson:
        from_lesson = _moved(s_to, b, source, a)
        first = _change(source, from_lesson, pair, memo)
    else:
        first = ChangeCreate(
            date=source.date,
            period_number=source.period_number,
            scope=ChangeScope.group,
            group_id=source.group_id,
            type=ChangeType.cancel,
            swap_pair_id=pair,
            memo=memo,
        )

    def verify() -> None:
        """전교·교사 단위 변경이 더 세서 의도대로 안 바뀌면 저장하지 않는다."""
        for ref, expected in ((source, from_lesson), (target, to_lesson)):
            s, cell = _find(db, ref)
            actual = (
                (cell.subject_id, cell.teacher_ids, s.room(cell))
                if cell is not None and cell.has_lesson
                else None
            )
            if actual != expected:
                raise ConflictError("이 칸에는 우선순위가 더 높은 변경이 있어 바꿀 수 없습니다")

    return create_changes(
        db, [first, _change(target, to_lesson, pair, memo)], user_id, verify=verify
    )
