"""시간표 덮어쓰기 — 기본 시간표 위에 변경(Change)을 얹어 하루치 시간표를 만든다.

DB를 만지지 않는 순수 함수만 둔다. 조회는 호출하는 쪽에서 하고 결과만 넘긴다.

우선순위 (위가 이김)
1. 공휴일·방학이면 수업 없음 → 빈 목록
2. 변경(Change). 한 칸에 여러 건이 걸리면 약한 것부터 적용하고 센 것이 나중에 덮어쓴다.
     scope:  all  >  teacher  >  group   (명세 4장. 전교 행사가 반·교사 변경을 이긴다)
     같은 scope 안에서: 특정 교시 > 종일(period_number 없음) → id가 큰(나중에 등록한) 것
3. 기본 시간표(BaseSlot). 같은 (교시, 그룹)에 기간이 겹치는 칸이 여럿이면
   effective_from이 늦은 것 → id가 큰 것
"""

import datetime as dt
import enum
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

from app.core.periods import is_afterschool
from app.models.tables import ChangeScope, ChangeType


class SlotLike(Protocol):
    @property
    def id(self) -> int: ...
    @property
    def weekday(self) -> int: ...
    @property
    def period_number(self) -> int: ...
    @property
    def subject_id(self) -> int: ...
    @property
    def room_id(self) -> int | None: ...
    @property
    def effective_from(self) -> dt.date: ...
    @property
    def effective_to(self) -> dt.date | None: ...
    @property
    def group_ids(self) -> Sequence[int]: ...
    @property
    def teacher_ids(self) -> Sequence[int]: ...


class ChangeLike(Protocol):
    @property
    def id(self) -> int: ...
    @property
    def date(self) -> dt.date: ...
    @property
    def period_number(self) -> int | None: ...
    @property
    def scope(self) -> ChangeScope: ...
    @property
    def group_id(self) -> int | None: ...
    @property
    def teacher_id(self) -> int | None: ...
    @property
    def type(self) -> ChangeType: ...
    @property
    def subject_id(self) -> int | None: ...
    @property
    def new_teacher_id(self) -> int | None: ...
    @property
    def co_teacher_ids(self) -> Sequence[int]: ...
    @property
    def room_id(self) -> int | None: ...
    @property
    def memo(self) -> str | None: ...
    @property
    def swap_pair_id(self) -> object | None: ...


class CellStatus(enum.StrEnum):
    normal = "normal"  # 기본 그대로
    changed = "changed"  # 교체·보강·교실변경 적용
    cancelled = "cancelled"  # 휴강
    event = "event"  # 행사


@dataclass(frozen=True)
class Cell:
    """하루 시간표의 한 칸 = (교시, 그룹)."""

    period_number: int
    group_id: int
    subject_id: int | None
    teacher_ids: tuple[int, ...]
    room_id: int | None  # 비면 그룹 홈교실
    status: CellStatus = CellStatus.normal
    base_slot_id: int | None = None  # 기본 시간표에 없던 칸이면 None
    change_ids: tuple[int, ...] = ()  # 적용된 변경, 적용 순서대로
    memo: str | None = None
    moved_away: bool = False  # 수업을 빈 칸으로 옮겨서 비게 된 자리 (휴강이 아님)

    @property
    def has_lesson(self) -> bool:
        """휴강·행사가 아니라 실제로 수업이 있는 칸인지."""
        return self.status in (CellStatus.normal, CellStatus.changed)


# ---------- 1단계: 기본 시간표 ----------
def _is_active(slot: SlotLike, date: dt.date) -> bool:
    return (
        slot.weekday == date.isoweekday()
        and slot.effective_from <= date
        and (slot.effective_to is None or date <= slot.effective_to)
    )


def base_cells(slots: Iterable[SlotLike], date: dt.date) -> dict[tuple[int, int], Cell]:
    """그날 유효한 기본 칸을 (교시, 그룹)별로 펼친다. 겹치면 늦게 시작한 칸이 이긴다."""
    winners: dict[tuple[int, int], SlotLike] = {}
    for slot in slots:
        if not _is_active(slot, date):
            continue
        for group_id in slot.group_ids:
            key = (slot.period_number, group_id)
            cur = winners.get(key)
            if cur is None or (slot.effective_from, slot.id) > (cur.effective_from, cur.id):
                winners[key] = slot

    cells = {}
    for (period, group_id), slot in winners.items():
        teachers = tuple(sorted(slot.teacher_ids))
        cells[(period, group_id)] = Cell(
            period_number=period,
            group_id=group_id,
            subject_id=slot.subject_id,
            teacher_ids=teachers,
            room_id=slot.room_id,
            base_slot_id=slot.id,
        )
    return cells


# ---------- 2단계: 변경 ----------
# 명세 4장 적용 우선순위: all > teacher > group (클수록 나중에 적용돼 이긴다)
_SCOPE_RANK = {ChangeScope.group: 0, ChangeScope.teacher: 1, ChangeScope.all: 2}


def _priority(change: ChangeLike) -> tuple[int, int, int]:
    """작을수록 먼저 적용 → 나중에 적용된(=큰) 쪽이 최종 결과가 된다."""
    narrow_period = 0 if change.period_number is None else 1
    return (_SCOPE_RANK[change.scope], narrow_period, change.id)


def _on_duty(cell: Cell) -> tuple[int, ...]:
    """교사 단위 변경을 걸 대상. 수업을 옮겨 비게 된 자리에는 아무도 없다."""
    return () if cell.moved_away else cell.teacher_ids


def _matches(
    change: ChangeLike,
    cell: Cell,
    parents: Mapping[int, Iterable[int]],
    on_duty: tuple[int, ...],
) -> bool:
    if change.period_number is not None and change.period_number != cell.period_number:
        return False
    match change.scope:
        case ChangeScope.all:
            return True
        case ChangeScope.group:
            # 반(1-1)에 건 변경은 그 반 소속 분반·이동수업에도 걸린다
            return change.group_id == cell.group_id or change.group_id in parents.get(
                cell.group_id, ()
            )
        case ChangeScope.teacher:
            return change.teacher_id in on_duty
    return False


def _swap_teacher(teachers: tuple[int, ...], old: int | None, new: int) -> tuple[int, ...]:
    """old를 new로 바꾼다. old가 없으면(또는 안 맡고 있으면) new 혼자 맡는다."""
    if old is not None and old in teachers:
        return tuple(sorted({new if t == old else t for t in teachers}))
    return (new,)


def _apply(cell: Cell, change: ChangeLike) -> Cell:
    upd: dict[str, object] = {
        "change_ids": (*cell.change_ids, change.id),
        "memo": change.memo or cell.memo,
        # 방과후 휴강도 2건이 묶이므로 정규 교시만 본다
        "moved_away": change.type == ChangeType.cancel
        and (
            cell.moved_away
            or (change.swap_pair_id is not None and not is_afterschool(cell.period_number))
        ),
    }
    match change.type:
        case ChangeType.cancel:
            upd["status"] = CellStatus.cancelled
        case ChangeType.event:
            upd["status"] = CellStatus.event
        case ChangeType.room:
            upd |= {"status": CellStatus.changed, "room_id": change.room_id}
        case ChangeType.substitute | ChangeType.swap:
            upd["status"] = CellStatus.changed
            if change.subject_id is not None:
                upd["subject_id"] = change.subject_id
            if change.new_teacher_id is not None:
                teachers = _swap_teacher(cell.teacher_ids, change.teacher_id, change.new_teacher_id)
                upd["teacher_ids"] = tuple(sorted({*teachers, *change.co_teacher_ids}))
            # 휴강한 자리에 새로 넣은 수업은 원래 수업의 특별실을 이어받지 않는다
            added = cell.status == CellStatus.cancelled and change.subject_id is not None
            if change.room_id is not None or added:
                upd["room_id"] = change.room_id
    return replace(cell, **upd)  # type: ignore[arg-type]


def _added_cell(change: ChangeLike) -> Cell | None:
    """기본 칸이 없는 자리에 수업을 넣는 변경(교체로 옮겨온 수업, 빈 교시 보강)."""
    if (
        change.type in (ChangeType.swap, ChangeType.substitute)
        and change.scope == ChangeScope.group
        and change.group_id is not None
        and change.period_number is not None
        and change.subject_id is not None
    ):
        return Cell(
            period_number=change.period_number,
            group_id=change.group_id,
            subject_id=None,
            teacher_ids=(),
            room_id=None,
        )
    return None


def resolve_day(
    date: dt.date,
    slots: Iterable[SlotLike],
    changes: Iterable[ChangeLike],
    *,
    parents: Mapping[int, Iterable[int]] | None = None,
    day_off: bool = False,
) -> list[Cell]:
    """하루치 시간표. (교시, 그룹) 순으로 정렬해 돌려준다.

    parents: 그룹 → 소속 반 id들 (group_parents). 반 단위 변경을 분반에도 걸 때 쓴다.
    day_off: 공휴일·방학이면 True → 변경과 상관없이 빈 목록.
    """
    if day_off:
        return []
    parents = parents or {}
    cells = base_cells(slots, date)
    todays = sorted((c for c in changes if c.date == date), key=_priority)

    for change in todays:
        new = _added_cell(change)
        if new is not None:
            cells.setdefault((new.period_number, new.group_id), new)

    # 교사 단위 변경은 반 단위 변경(교체·보강)까지 반영한 담당 교사에게 건다.
    # 수업을 맞바꾼 교사가 출장을 가면 원래 자리가 아니라 옮긴 자리의 수업이 빠진다.
    on_duty: dict[tuple[int, int], tuple[int, ...]] | None = None
    for change in todays:
        if on_duty is None and change.scope != ChangeScope.group:
            on_duty = {key: _on_duty(cell) for key, cell in cells.items()}
        for key, cell in cells.items():
            if _matches(change, cell, parents, on_duty[key] if on_duty else ()):
                cells[key] = _apply(cell, change)

    return [cells[k] for k in sorted(cells)]
