"""시간표 충돌 검증 — 하루치 시간표에서 겹침·고정 위반 등을 찾는다."""

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from itertools import combinations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import ChangeType, Group, Room, SlotLock, Teacher
from app.schemas.issue import IssueCode, Severity
from app.services.overlay import Cell, CellStatus
from app.services.schedule import Schedule, days_between, load_schedule

_WARNINGS = {IssueCode.no_effect, IssueCode.swap_unpaired}


@dataclass(frozen=True)
class Issue:
    code: IssueCode
    date: dt.date
    message: str
    period_number: int | None = None
    group_ids: tuple[int, ...] = ()
    teacher_id: int | None = None
    room_id: int | None = None
    change_ids: tuple[int, ...] = ()
    detail: tuple[object, ...] = ()  # 같은 자리라도 이 값이 다르면 다른 문제로 본다

    @property
    def severity(self) -> Severity:
        return Severity.warning if self.code in _WARNINGS else Severity.error

    def _spot(self) -> tuple[object, ...]:
        return (
            self.code,
            self.date,
            self.period_number,
            self.teacher_id,
            self.room_id,
            self.detail,
        )

    def is_covered_by(self, other: "Issue") -> bool:
        return self._spot() == other._spot() and set(self.group_ids) <= set(other.group_ids)


def new_issues(before: Iterable[Issue], after: Iterable[Issue]) -> list[Issue]:
    """after에서 새로 생긴 것만. 원래 있던 충돌 때문에 다른 변경까지 막지 않기 위해서다."""
    before = list(before)
    return [a for a in after if not any(a.is_covered_by(b) for b in before)]


def find_issues(s: Schedule, day: dt.date) -> list[Issue]:
    cells = s.cells(day)
    by_period: dict[int, list[Cell]] = defaultdict(list)
    for cell in cells:
        if cell.has_lesson:
            by_period[cell.period_number].append(cell)

    issues: list[Issue] = []
    for period, lessons in by_period.items():
        issues += _double_booked(s, day, period, lessons)
        issues += _group_overlap(s, day, period, lessons)
    issues += _locked(s, day, cells)
    issues += _change_warnings(s, day, cells)
    return issues


# ---------- 겹침 ----------
def _same_lesson(s: Schedule, a: Cell, b: Cell) -> bool:
    """합반처럼 실제로는 한 수업인지."""
    if a.subject_id != b.subject_id or a.teacher_ids != b.teacher_ids:
        return False
    if a.base_slot_id is not None and a.base_slot_id == b.base_slot_id:
        return a.room_id == b.room_id
    return s.room(a) is not None and s.room(a) == s.room(b)


def _clashes(s: Schedule, cells: list[Cell]) -> bool:
    return any(not _same_lesson(s, a, b) for a, b in combinations(cells, 2))


def _change_ids(cells: Iterable[Cell]) -> tuple[int, ...]:
    return tuple(sorted({i for c in cells for i in c.change_ids}))


def _double_booked(s: Schedule, day: dt.date, period: int, lessons: list[Cell]) -> Iterator[Issue]:
    by_teacher: dict[int, list[Cell]] = defaultdict(list)
    by_room: dict[int, list[Cell]] = defaultdict(list)
    for cell in lessons:
        for teacher_id in cell.teacher_ids:
            by_teacher[teacher_id].append(cell)
        room_id = s.room(cell)
        if room_id is not None:
            by_room[room_id].append(cell)

    for teacher_id, cells in by_teacher.items():
        if _clashes(s, cells):
            yield Issue(
                IssueCode.teacher_double,
                day,
                "{teacher} 선생님 수업이 겹칩니다 ({groups})",
                period,
                group_ids=tuple(sorted(c.group_id for c in cells)),
                teacher_id=teacher_id,
                change_ids=_change_ids(cells),
            )
    for room_id, cells in by_room.items():
        if _clashes(s, cells):
            yield Issue(
                IssueCode.room_double,
                day,
                "{room} 교실이 겹칩니다 ({groups})",
                period,
                group_ids=tuple(sorted(c.group_id for c in cells)),
                room_id=room_id,
                change_ids=_change_ids(cells),
            )


def _group_overlap(s: Schedule, day: dt.date, period: int, lessons: list[Cell]) -> Iterator[Issue]:
    """반 수업과 그 반의 분반·이동수업이 같은 교시. 분반끼리 나란히 있는 건 정상이다."""
    by_group = {c.group_id: c for c in lessons}
    for cell in lessons:
        for parent_id in s.parents.get(cell.group_id, ()):
            parent = by_group.get(parent_id)
            if parent is not None and not _same_lesson(s, cell, parent):
                yield Issue(
                    IssueCode.group_double,
                    day,
                    "반 수업과 분반 수업이 겹칩니다 ({groups})",
                    period,
                    group_ids=tuple(sorted((cell.group_id, parent_id))),
                    change_ids=_change_ids((cell, parent)),
                )


# ---------- 고정된 칸 ----------
def _lock_matches(s: Schedule, lock: SlotLock, day: dt.date, cell: Cell, base: Cell | None) -> bool:
    """lock에 적힌 조건을 모두 만족하면 걸린다. 비어 있는 조건은 따지지 않는다."""
    both = [c for c in (cell, base) if c is not None]
    return (
        lock.period_number == cell.period_number
        and lock.date in (None, day)
        and lock.weekday in (None, day.isoweekday())
        and (lock.group_id is None or s.in_group(cell, lock.group_id))
        and (lock.teacher_id is None or any(lock.teacher_id in c.teacher_ids for c in both))
        and (lock.room_id is None or any(lock.room_id == s.room(c) for c in both))
    )


def find_lock(s: Schedule, day: dt.date, cell: Cell, base: Cell | None) -> SlotLock | None:
    return next((x for x in s.locks if _lock_matches(s, x, day, cell, base)), None)


def lock_issue(day: dt.date, cell: Cell, lock: SlotLock) -> Issue:
    reason = f": {lock.reason}" if lock.reason else ""
    return Issue(
        IssueCode.slot_locked,
        day,
        "고정된 칸이라 바꿀 수 없습니다 ({groups})" + _escape(reason),
        cell.period_number,
        group_ids=(cell.group_id,),
        change_ids=cell.change_ids,
        detail=(cell.status, cell.subject_id, cell.teacher_ids, cell.room_id),
    )


def _locked(s: Schedule, day: dt.date, cells: list[Cell]) -> Iterator[Issue]:
    base = s.base(day)
    for cell in cells:
        old = base.get((cell.period_number, cell.group_id))
        value = (cell.status, cell.subject_id, cell.teacher_ids, cell.room_id)
        if not cell.change_ids or (
            old is not None
            and value[1:] == (old.subject_id, old.teacher_ids, old.room_id)
            and cell.status == CellStatus.changed
        ):
            continue  # 실제로 달라진 게 없음
        lock = find_lock(s, day, cell, old)
        if lock is not None:
            yield lock_issue(day, cell, lock)


# ---------- 경고 ----------
def _change_warnings(s: Schedule, day: dt.date, cells: list[Cell]) -> Iterator[Issue]:
    applied = {i for c in cells for i in c.change_ids}
    for change in s.changes.get(day, ()):
        groups = (change.group_id,) if change.group_id is not None else ()
        if change.id not in applied:
            yield Issue(
                IssueCode.no_effect,
                day,
                "공휴일·방학이거나 학기 중이 아니어서 변경이 적용되지 않습니다"
                if s.is_off(day)
                else "변경이 적용되는 수업이 없습니다",
                change.period_number,
                group_ids=groups,
                teacher_id=change.teacher_id,
                change_ids=(change.id,),
                detail=(change.id,),
            )
        if change.type == ChangeType.swap and s.swap_counts.get(change.swap_pair_id) != 2:
            yield Issue(
                IssueCode.swap_unpaired,
                day,
                "교체는 2건이 한 묶음이어야 합니다",
                change.period_number,
                group_ids=groups,
                teacher_id=change.teacher_id,
                change_ids=(change.id,),
                detail=(change.id,),
            )


# ---------- 메시지 ----------
def _escape(text: str) -> str:
    return text.replace("{", "{{").replace("}", "}}")


def with_names(db: Session, issues: list[Issue]) -> list[Issue]:
    """메시지의 {teacher}·{room}·{groups} 자리를 실제 이름으로 채운다."""
    teacher_ids = {i.teacher_id for i in issues if i.teacher_id is not None}
    room_ids = {i.room_id for i in issues if i.room_id is not None}
    group_ids = {g for i in issues for g in i.group_ids}
    teachers = {
        k: v
        for k, v in db.execute(select(Teacher.id, Teacher.name).where(Teacher.id.in_(teacher_ids)))
    }
    rooms = {k: v for k, v in db.execute(select(Room.id, Room.name).where(Room.id.in_(room_ids)))}
    groups = {
        k: v for k, v in db.execute(select(Group.id, Group.code).where(Group.id.in_(group_ids)))
    }
    return [
        replace(
            i,
            message=i.message.format(
                teacher=teachers.get(i.teacher_id or 0, "?"),
                room=rooms.get(i.room_id or 0, "?"),
                groups=", ".join(groups.get(g, "?") for g in i.group_ids),
            ),
        )
        for i in issues
    ]


def list_issues(db: Session, start: dt.date, end: dt.date) -> list[Issue]:
    s = load_schedule(db, start, end)
    issues = [i for day in days_between(start, end) for i in find_issues(s, day)]
    issues.sort(key=lambda i: (i.date, i.period_number or 0, i.code, i.group_ids))
    return with_names(db, issues)
