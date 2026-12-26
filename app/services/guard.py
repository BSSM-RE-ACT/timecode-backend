"""시간표를 바꾸는 쓰기의 공통 절차 — 순서 세우기와 바꾸기 전후 비교.

원래 있던 문제는 막지 않고, 이번 쓰기로 새로 생긴 충돌만 막는다.
"""

import datetime as dt
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.tables import Term
from app.schemas.base_slot import BaseSlotCreate
from app.schemas.issue import IssueCode, IssueRead, Severity
from app.services.common import ConflictError, rollback
from app.services.conflict import Issue, find_issues, find_lock, lock_issue, new_issues, with_names
from app.services.overlay import Cell
from app.services.schedule import Schedule, load_schedule

# advisory lock 구분 번호. 8은 방과후 강좌 편성(afterschool.py)이 쓴다
_DAY_LOCK = 7
_BASE_LOCK = 9
_MAX_RANGE = 200  # 이보다 넓게 떨어진 날짜는 하루씩 읽는다

Key = tuple[dt.date, int, int]  # 날짜, 교시, 그룹


# ---------- 순서 세우기 ----------
def lock_days(db: Session, days: Iterable[dt.date]) -> None:
    """같은 날짜의 등록을 한 줄로 세운다. 동시에 검증을 통과해 겹치는 걸 막는다."""
    db.execute(select(func.pg_advisory_xact_lock_shared(_BASE_LOCK, 0)))
    for day in sorted(set(days)):
        db.execute(select(func.pg_advisory_xact_lock(_DAY_LOCK, day.toordinal())))


def lock_base(db: Session) -> None:
    """기본 시간표를 바꾸는 동안 다른 시간표 쓰기를 모두 기다리게 한다."""
    db.execute(select(func.pg_advisory_xact_lock(_BASE_LOCK, 0)))


# ---------- 전후 비교 ----------
@dataclass
class Snapshot:
    issues: list[Issue] = field(default_factory=list)
    cells: dict[Key, tuple[Schedule, Cell]] = field(default_factory=dict)

    def add(self, other: "Snapshot") -> None:
        self.issues += other.issues
        self.cells |= other.cells


def snapshot_of(s: Schedule, days: Iterable[dt.date]) -> Snapshot:
    snap = Snapshot()
    for day in days:
        snap.issues += find_issues(s, day)
        for cell in s.cells(day):
            snap.cells[(day, cell.period_number, cell.group_id)] = (s, cell)
    return snap


def take(db: Session, days: Iterable[dt.date]) -> Snapshot:
    days = sorted(set(days))
    if days and (days[-1] - days[0]).days <= _MAX_RANGE:
        return snapshot_of(load_schedule(db, days[0], days[-1]), days)
    snap = Snapshot()
    for day in days:
        snap.add(snapshot_of(load_schedule(db, day, day), [day]))
    return snap


def _shown(found: tuple[Schedule, Cell] | None) -> tuple[object, ...] | None:
    """화면에 보이는 내용. 수업이 없는 칸은 None."""
    if found is None or found[1].moved_away:
        return None
    cell = found[1]
    kind = "lesson" if cell.has_lesson else cell.status
    return kind, cell.subject_id, cell.teacher_ids, cell.room_id


def _locked_changes(before: Snapshot, after: Snapshot) -> Iterator[Issue]:
    """고정된 칸의 내용이 달라졌으면 문제. 변경을 지우거나 되돌려서 달라지는 것도 잡는다."""
    for key in sorted(before.cells.keys() | after.cells.keys()):
        old, new = before.cells.get(key), after.cells.get(key)
        if _shown(old) == _shown(new):
            continue
        day, period, group_id = key
        for found in (new, old):
            if found is None:
                continue
            s, cell = found
            lock = find_lock(s, day, cell, s.base(day).get((period, group_id)))
            if lock is not None:
                yield lock_issue(day, cell, lock)
                break


def compare(before: Snapshot, after: Snapshot, *, locks: bool = True) -> list[Issue]:
    """이번에 새로 생긴 문제."""
    issues = [i for i in new_issues(before.issues, after.issues) if i.code != IssueCode.slot_locked]
    return issues + (list(_locked_changes(before, after)) if locks else [])


def split(db: Session, issues: list[Issue]) -> tuple[list[IssueRead], list[IssueRead]]:
    """(등록을 막는 충돌, 알려주기만 하는 경고)"""
    reads = [IssueRead.model_validate(i) for i in with_names(db, issues)]
    return (
        [r for r in reads if r.severity == Severity.error],
        [r for r in reads if r.severity == Severity.warning],
    )


def reject(db: Session, conflicts: list[IssueRead]) -> None:
    if not conflicts:
        return
    rollback(db)
    more = f" 외 {len(conflicts) - 1}건" if len(conflicts) > 1 else ""
    raise ConflictError(
        f"시간표가 충돌합니다. {conflicts[0].message}{more}",
        conflicts=[c.model_dump(mode="json") for c in conflicts],
    )


# ---------- 기본 시간표 ----------
def slot_days(db: Session, slots: Iterable[BaseSlotCreate]) -> set[dt.date]:
    """그 칸들이 앞으로 열리는 모든 날. 지난 날은 바꿔도 막을 이유가 없어 보지 않는다."""
    days: set[dt.date] = set()
    for slot in slots:
        term = db.get(Term, slot.term_id)
        if term is None:
            continue
        day = max(term.start_date, slot.effective_from, dt.date.today())
        day += dt.timedelta(days=(slot.weekday - day.isoweekday()) % 7)
        end = min(term.end_date, slot.effective_to or term.end_date)
        while day <= end:
            days.add(day)
            day += dt.timedelta(days=7)
    return days
