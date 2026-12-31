"""한 번에 저장한 교체 가운데 같이 되돌려야 하는 것 찾기.

세 수업 돌리기나 다른 반도 함께 바꾸기는 교체 여러 쌍으로 저장된다. 한 쌍만 되돌리면
다른 수업을 덮어써서 수업이 사라지거나 두 번 생기므로, 시간이 이어진 쌍은 한 묶음으로 본다.
"""

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.periods import is_afterschool
from app.models.tables import Change, ChangeLog, ChangeScope

Cell = tuple[str, int, int]  # 날짜, 교시, 반
Move = tuple[str, Cell]  # 교체 쌍 번호, 그 쌍이 바꾸는 칸
Values = Mapping[str, Any]


def move_of(change: Values) -> Move | None:
    """교체로 바뀌는 칸. 교체가 아니거나 방과후 변경이면 None. 이력에 적힌 값도 받는다."""
    pair, period, group = (change.get(k) for k in ("swap_pair_id", "period_number", "group_id"))
    if pair is None or period is None or group is None or is_afterschool(period):
        return None
    return str(pair), (str(change["date"]), period, group)


def _values(change: Change) -> Values:
    return {k: getattr(change, k) for k in ("swap_pair_id", "period_number", "group_id", "date")}


def linked(start: str, moves: Iterable[Move]) -> set[str]:
    """start와 같은 시간을 거쳐 이어진 쌍. moves는 한 번에 저장한 교체들."""
    times: dict[str, set[tuple[str, int]]] = defaultdict(set)
    for pair, (day, period, _) in moves:
        times[pair].add((day, period))
    found, todo = {start}, [start]
    while todo:
        mine = times[todo.pop()]
        near = {p for p, theirs in times.items() if p not in found and mine & theirs}
        found |= near
        todo += near
    return found


def linked_pairs(db: Session, change: Change) -> set[str]:
    """이 교체와 같이 지울 쌍. 처음 등록한 작업이 같은 교체에서 찾는다."""
    mine = move_of(_values(change))
    if mine is None:
        return {str(change.swap_pair_id)}
    created = (ChangeLog.entity == "change", ChangeLog.action == "create")
    op = select(func.min(ChangeLog.op_id)).where(*created, ChangeLog.entity_id == change.id)
    saved = db.scalars(
        select(Change).where(
            Change.swap_pair_id.is_not(None),
            Change.id.in_(
                select(ChangeLog.entity_id).where(*created, ChangeLog.op_id == op.scalar_subquery())
            ),
        )
    )
    return linked(mine[0], [m for c in saved if (m := move_of(_values(c)))])


def covered[K](db: Session, units: Mapping[K, Mapping[int, Values]]) -> set[K]:
    """같이 되돌릴 묶음(변경 id → 값) 가운데, 그 칸에 나중에 다른 변경이 걸린 교체가 있는 것.

    먼저 한 교체만 되돌리면 나중 변경이 엉뚱한 수업에 걸린다.
    """
    moves = {
        key: {i: m[1] for i, values in unit.items() if (m := move_of(values))}
        for key, unit in units.items()
    }
    cells = {cell for unit in moves.values() for cell in unit.values()}
    if not cells:
        return set()
    here: dict[Cell, set[int]] = defaultdict(set)
    rows = db.execute(
        select(Change.id, Change.date, Change.period_number, Change.group_id).where(
            Change.scope == ChangeScope.group,
            Change.date.in_({dt.date.fromisoformat(day) for day, _, _ in cells}),
            Change.group_id.in_({group for _, _, group in cells}),
            Change.period_number.is_not(None),
        )
    )
    for id_, day, period, group in rows:
        here[str(day), period, group].add(id_)
    return {
        key
        for key, unit in moves.items()
        if any(max(here[cell] - unit.keys(), default=0) > i for i, cell in unit.items())
    }
