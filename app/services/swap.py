"""교체 — 두 칸의 수업을 맞바꾸고, 바꿀 수 있는 칸을 찾는다.

무엇을 등록할지는 _plan 한 곳에서 정한다. 후보 찾기(find_candidates)는 그 결과를 저장하지 않고
시간표에 얹어 등록할 때와 똑같이 검사하므로, 된다고 나온 후보는 그대로 저장된다.
"""

import datetime as dt
import uuid
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.tables import Change, ChangeScope, ChangeType, WriteSource
from app.schemas.change import (
    CellRef,
    ChangeBatchRead,
    ChangeCreate,
    CheckedCellRef,
    SwapCandidates,
    SwapChain,
    SwapStep,
    SwapTarget,
    VersionedCellRef,
)
from app.schemas.issue import IssueCode, Severity
from app.services.change import STALE, create_changes
from app.services.common import ConflictError, InvalidError
from app.services.conflict import Issue, with_names
from app.services.free import is_away
from app.services.guard import Snapshot, compare, lock_days, snapshot_of
from app.services.overlay import Cell, CellStatus
from app.services.schedule import Schedule, days_between, load_schedule

Lesson = tuple[int | None, tuple[int, ...], int | None]  # 과목, 교사들, 교실
Key = tuple[dt.date, int, int]  # 날짜, 교시, 그룹
Days = Mapping[dt.date, Schedule]
Ref = CellRef | CheckedCellRef | VersionedCellRef

OVERRIDDEN = "이 칸에는 우선순위가 더 높은 변경이 있어 바꿀 수 없습니다"
MAX_CHAINS = 20
CHAINS_PER_TARGET = 3  # 한 칸에 넣는 방법만 잔뜩 나오지 않게
# 저장하지 않은 변경에 붙이는 번호. 나중에 등록한 변경처럼 이기도록 크게 잡는다
_UNSAVED = 2_000_000_000


# ---------- 한 번의 교체 ----------
@dataclass
class _Plan:
    changes: list[ChangeCreate]
    expected: dict[Key, Lesson | None]  # 저장한 뒤 두 칸에 보여야 하는 수업


def _key(ref: Ref) -> Key:
    return ref.date, ref.period_number, ref.group_id


def _cell(days: Days, key: Key) -> Cell | None:
    day, period, group_id = key
    cells = days[day].cells(day)
    return next((c for c in cells if (c.period_number, c.group_id) == (period, group_id)), None)


def _lesson(s: Schedule, cell: Cell | None) -> Lesson | None:
    if cell is None or not cell.has_lesson:
        return None
    return cell.subject_id, cell.teacher_ids, s.room(cell)


def _moved(s: Schedule, cell: Cell, to: Key, old: Cell | None) -> Lesson:
    """cell의 수업을 to로 옮겼을 때의 내용. 홈교실 수업이면 옮긴 반의 홈교실을 쓴다."""
    if cell.subject_id is None or not cell.teacher_ids:
        raise InvalidError("과목과 교사가 정해진 수업만 끌어서 바꿀 수 있습니다")
    home = s.home_rooms.get(cell.group_id)
    room = s.room(cell)
    if room == home:
        room = s.home_rooms.get(to[2])
    if room is None and old is not None and old.room_id is not None:
        raise InvalidError("홈교실이 등록되지 않은 반이라 교실을 정할 수 없습니다")
    return cell.subject_id, cell.teacher_ids, room


def _change(to: Key, lesson: Lesson | None, pair: uuid.UUID, memo: str | None) -> ChangeCreate:
    day, period, group_id = to
    spot = ChangeCreate(
        date=day,
        period_number=period,
        scope=ChangeScope.group,
        group_id=group_id,
        type=ChangeType.cancel,
        swap_pair_id=pair,
        memo=memo,
    )
    if lesson is None:
        return spot
    subject_id, teacher_ids, room_id = lesson
    return spot.model_copy(
        update={
            "type": ChangeType.swap,
            "subject_id": subject_id,
            "new_teacher_id": teacher_ids[0],
            "co_teacher_ids": list(teacher_ids[1:]),
            "room_id": room_id,
        }
    )


def _plan(days: Days, source: Key, target: Key, memo: str | None = None) -> _Plan:
    """두 칸의 수업을 맞바꾸는 변경 2건. target이 비어 있거나 휴강이면 그 자리로 옮긴다."""
    if source == target:
        raise InvalidError("같은 칸으로는 옮길 수 없습니다")
    s_from, s_to = days[source[0]], days[target[0]]
    a, b = _cell(days, source), _cell(days, target)
    if a is None or not a.has_lesson:
        raise InvalidError("옮길 수업이 없습니다")
    if s_to.is_off(target[0]):
        raise InvalidError("공휴일·방학이거나 학기 중이 아닌 날로는 옮길 수 없습니다")
    if not s_to.has_period(target[0], target[1]):
        raise InvalidError("그날 교시표에 없는 교시로는 옮길 수 없습니다")
    if b is not None and b.status == CellStatus.event:
        raise InvalidError("행사가 있는 칸으로는 옮길 수 없습니다")

    pair = uuid.uuid4()
    to_target = _moved(s_from, a, target, b)
    to_source = _moved(s_to, b, source, a) if b is not None and b.has_lesson else None
    return _Plan(
        changes=[_change(source, to_source, pair, memo), _change(target, to_target, pair, memo)],
        expected={source: to_source, target: to_target},
    )


def _is_applied(days: Days, expected: Mapping[Key, Lesson | None]) -> bool:
    """전교·교사 단위 변경이 더 세면 등록해도 의도대로 바뀌지 않는다."""
    return all(_lesson(days[key[0]], _cell(days, key)) == want for key, want in expected.items())


# ---------- 저장 ----------
def _load(db: Session, days: Iterable[dt.date]) -> dict[dt.date, Schedule]:
    return {day: load_schedule(db, day, day) for day in set(days)}


def _check_versions(days: Days, refs: Iterable[CheckedCellRef | VersionedCellRef]) -> None:
    for ref in refs:
        now = days[ref.date].version(ref.date, _cell(days, _key(ref)))
        if ref.version not in (None, now):
            raise ConflictError(STALE)


def swap_cells(
    db: Session, source: CheckedCellRef, target: CheckedCellRef, memo: str | None, user_id: int
) -> ChangeBatchRead:
    return _save(db, [(source, target)], memo, user_id)


def swap_batch(
    db: Session, steps: Sequence[SwapStep], memo: str | None, user_id: int
) -> ChangeBatchRead:
    """여러 교체를 차례로 적용한다. 마지막 결과에 문제가 있으면 전부 취소."""
    return _save(db, [(s.source, s.target) for s in steps], memo, user_id)


def _save(
    db: Session,
    swaps: Sequence[tuple[CheckedCellRef | VersionedCellRef, CheckedCellRef | VersionedCellRef]],
    memo: str | None,
    user_id: int,
) -> ChangeBatchRead:
    refs = [ref for swap in swaps for ref in swap]
    dates = {ref.date for ref in refs}
    lock_days(db, dates)
    days = _load(db, dates)
    _check_versions(days, refs)
    result = _simulate(days, [(_key(a), _key(b)) for a, b in swaps], memo)

    def verify() -> None:
        if not _is_applied(_load(db, dates), result.expected):
            raise ConflictError(OVERRIDDEN)

    return create_changes(db, result.changes, user_id, verify=verify)


# ---------- 저장하지 않고 얹어 보기 ----------
@dataclass
class _Result(_Plan):
    days: Days


def _unsaved(item: ChangeCreate, number: int) -> Change:
    return Change(
        **item.model_dump(), id=_UNSAVED + number, version=1, created_by=0, source=WriteSource.web
    )


def _with_changes(days: Days, changes: Sequence[Change]) -> Days:
    """days에 changes를 얹은 시간표. 원본은 바꾸지 않는다."""
    result = dict(days)
    pairs = {c.swap_pair_id: 2 for c in changes}
    for day in {c.date for c in changes}:
        s = days[day]
        mine = [c for c in changes if c.date == day]
        result[day] = replace(
            s,
            changes={**s.changes, day: [*s.changes.get(day, ()), *mine]},
            swap_counts=s.swap_counts | pairs,
        )
    return result


def _simulate(days: Days, swaps: Sequence[tuple[Key, Key]], memo: str | None = None) -> _Result:
    """앞 교체의 결과 위에 다음 교체를 얹는다."""
    changes: list[ChangeCreate] = []
    expected: dict[Key, Lesson | None] = {}
    now = days
    for source, target in swaps:
        plan = _plan(now, source, target, memo)
        number = len(changes)
        now = _with_changes(now, [_unsaved(c, number + i) for i, c in enumerate(plan.changes)])
        changes += plan.changes
        expected |= plan.expected
    return _Result(changes=changes, expected=expected, days=now)


# ---------- 후보 찾기 ----------
class _Finder:
    """한 주(week)에서 고른 칸과 바꿀 수 있는 칸을 찾는다. days에는 고른 칸의 날도 있어야 한다."""

    def __init__(self, days: Days, week: Sequence[dt.date], source: Key):
        self.source = source
        self.days = days
        self.before = {day: snapshot_of(s, [day]) for day, s in days.items()}
        periods = range(1, get_settings().max_period + 1)
        self.keys = [
            (day, n, source[2])
            for day in week
            for n in periods
            if not days[day].is_off(day)
            and days[day].has_period(day, n)
            and (day, n, source[2]) != source
        ]
        self.busy_teachers: set[tuple[dt.date, int, int, int]] = set()
        self.busy_rooms: set[tuple[dt.date, int, int, int]] = set()
        for day, s in days.items():
            for cell in s.cells(day):
                if cell.has_lesson:
                    at = (day, cell.period_number, cell.group_id)
                    self.busy_teachers |= {(*at, t) for t in cell.teacher_ids}
                    room = s.room(cell)
                    if room is not None:
                        self.busy_rooms.add((*at, room))
        self.groups = {c[2] for c in self.busy_teachers | self.busy_rooms} - {source[2]}

    def lesson(self, key: Key) -> Lesson | None:
        return _lesson(self.days[key[0]], _cell(self.days, key))

    def problem(self, swaps: Sequence[tuple[Key, Key]]) -> str | Issue | None:
        """등록할 때와 같은 검사. 문제가 없으면 None."""
        try:
            result = _simulate(self.days, swaps)
        except InvalidError as e:
            return e.detail
        touched = {key[0] for key in result.expected}
        before, after = Snapshot(), Snapshot()
        for day in touched:
            before.add(self.before[day])
            after.add(snapshot_of(result.days[day], [day]))
        errors = [i for i in compare(before, after) if i.severity == Severity.error]
        if errors:
            return errors[0]
        return None if _is_applied(result.days, result.expected) else OVERRIDDEN

    def fits(self, lesson: Lesson | None, at: Key) -> bool:
        """그 시간에 교사와 교실이 비어 있는지만 빠르게 본다. 남은 후보는 problem으로 확인한다."""
        if lesson is None:
            return True
        _, teachers, room = lesson
        day, period, _ = at
        return not any(
            (day, period, g, t) in self.busy_teachers for g in self.groups for t in teachers
        ) and (
            room is None or not any((day, period, g, room) in self.busy_rooms for g in self.groups)
        )

    def chains(self, blocked: Sequence[Key]) -> Iterator[list[tuple[Key, Key]]]:
        """target의 수업을 via로 보낸 뒤 고른 수업을 target에 넣는다.

        결과: 고른 수업 → target, target 수업 → via, via 수업 → 고른 칸.
        """
        mine = self.lesson(self.source)
        away = {
            key: {t for t in _teachers(mine) if is_away(self.days[key[0]], key[0], key[1], t)}
            for key in blocked
        }
        found = []
        for target in blocked:
            theirs = self.lesson(target)
            if theirs is None or away[target] or not self.fits(mine, target):
                continue
            for via in self.keys:
                if via == target or not self.fits(theirs, via):
                    continue
                if self.fits(self.lesson(via), self.source):
                    found.append((target, via))
        day = self.source[0]
        found.sort(key=lambda x: (x[0][0] != day, x[1][0] != day))  # 안정 정렬: 날짜·교시 순 유지
        given: Counter[Key] = Counter()
        for target, via in found:
            swaps = [(target, via), (self.source, target)]
            if given[target] < CHAINS_PER_TARGET and self.problem(swaps) is None:
                given[target] += 1
                yield swaps


def _teachers(lesson: Lesson | None) -> tuple[int, ...]:
    return lesson[1] if lesson else ()


def _week_of(day: dt.date) -> list[dt.date]:
    """그 날이 있는 주의 월~금."""
    monday = day - dt.timedelta(days=day.weekday())
    return days_between(monday, monday + dt.timedelta(days=4))


def find_candidates(db: Session, ref: CellRef, week_of: dt.date | None = None) -> SwapCandidates:
    """week_of가 있는 주(없으면 고른 수업의 주), 같은 학급에서 바꿀 수 있는 칸. 저장하지 않는다."""
    if ref.date.weekday() > 4:
        raise InvalidError("월~금요일의 수업만 고를 수 있습니다")
    week = _week_of(week_of or ref.date)
    s = load_schedule(db, week[0], week[-1])
    days = {day: s for day in week}
    if ref.date not in days:
        days[ref.date] = load_schedule(db, ref.date, ref.date)
    source = _key(ref)
    finder = _Finder(days, week, source)
    cell = _cell(finder.days, source)
    if cell is None or not cell.has_lesson:
        raise InvalidError("옮길 수업이 없습니다")
    if cell.subject_id is None or not cell.teacher_ids:
        raise InvalidError("과목과 교사가 정해진 수업만 바꿀 수 있습니다")

    mine = finder.lesson(source)
    problems: dict[Key, str | Issue | None] = {}
    for key in finder.keys:
        same = finder.lesson(key) == mine
        problems[key] = (
            "같은 수업이라 바꿔도 그대로입니다" if same else finder.problem([(source, key)])
        )
    issues = {k: p for k, p in problems.items() if isinstance(p, Issue)}
    named = dict(zip(issues, with_names(db, list(issues.values())), strict=True))

    def version(key: Key) -> str:
        return days[key[0]].version(key[0], _cell(days, key))

    def versioned(key: Key) -> VersionedCellRef:
        day, period, group_id = key
        return VersionedCellRef(
            date=day, period_number=period, group_id=group_id, version=version(key)
        )

    targets = []
    for key, problem in problems.items():
        reason = named[key].message if isinstance(problem, Issue) else problem
        targets.append(
            SwapTarget(
                **versioned(key).model_dump(),
                kind="move" if finder.lesson(key) is None else "swap",
                ok=problem is None,
                reason=reason,
            )
        )
    # 다른 칸을 거쳐서 풀리는 것은 교사·교실·반이 겹쳐서 안 되는 칸뿐이다
    blocked = [k for k, issue in issues.items() if issue.code != IssueCode.slot_locked]
    chains: list[SwapChain] = []
    for swaps in finder.chains(blocked):
        steps = [SwapStep(source=versioned(a), target=versioned(b)) for a, b in swaps]
        chains.append(SwapChain(steps=steps))
        if len(chains) == MAX_CHAINS:
            break
    return SwapCandidates(source=versioned(source), targets=targets, chains=chains)
