"""기간 안의 시간표 계산에 필요한 데이터를 한 번에 읽어 둔다 (계산 규칙은 overlay.py)."""

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.periods import AFTERSCHOOL_PERIODS, is_afterschool
from app.models.tables import (
    AcademicEvent,
    Change,
    DaySchedule,
    EventKind,
    Group,
    GroupParent,
    Holiday,
    Period,
    PeriodSet,
    SlotLock,
    Term,
)
from app.schemas.base_slot import BaseSlotRead
from app.services.base_slot import list_slots
from app.services.overlay import Cell, base_cells, resolve_day


def days_between(start: dt.date, end: dt.date) -> list[dt.date]:
    return [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]


EMPTY = "empty"  # 기본 수업도 변경도 없는 칸의 버전


@dataclass
class Schedule:
    """공휴일·방학·학기 밖인 날은 slots에 없다."""

    slots: dict[dt.date, list[BaseSlotRead]] = field(default_factory=dict)
    changes: dict[dt.date, list[Change]] = field(default_factory=lambda: defaultdict(list))
    periods: dict[dt.date, set[int]] = field(default_factory=dict)  # 교시표를 따로 정한 날만
    # 그날 교시표에 있는 방과후 교시. 정규와 달리 기본 교시표도 따진다
    afterschool: dict[dt.date, set[int]] = field(default_factory=dict)
    parents: dict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    home_rooms: dict[int, int | None] = field(default_factory=dict)
    locks: list[SlotLock] = field(default_factory=list)
    swap_counts: dict[object, int] = field(default_factory=dict)

    def is_off(self, day: dt.date) -> bool:
        return day not in self.slots

    def has_period(self, day: dt.date, period: int) -> bool:
        """단축·시험 등 그날 교시표에 없는 교시는 수업이 없다 (명세 4장)."""
        if is_afterschool(period):
            return period in self.afterschool.get(day, ())
        return day not in self.periods or period in self.periods[day]

    def base(self, day: dt.date) -> dict[tuple[int, int], Cell]:
        cells = base_cells(self.slots.get(day, []), day)
        return {k: c for k, c in cells.items() if self.has_period(day, c.period_number)}

    def cells(self, day: dt.date, changes: list[Change] | None = None) -> list[Cell]:
        """changes를 주면 그날 변경 대신 그것만 적용한다."""
        cells = resolve_day(
            day,
            self.slots.get(day, []),
            self.changes.get(day, []) if changes is None else changes,
            parents=self.parents,
            day_off=self.is_off(day),
        )
        return [c for c in cells if self.has_period(day, c.period_number)]

    def version(self, day: dt.date, cell: Cell | None) -> str:
        """그 칸을 이루는 기본 칸과 변경들의 버전. 하나라도 바뀌면 달라진다."""
        if cell is None or (cell.base_slot_id is None and not cell.change_ids):
            return EMPTY
        slots = [s for s in self.slots.get(day, ()) if s.id == cell.base_slot_id]
        changes = [c for c in self.changes.get(day, ()) if c.id in cell.change_ids]
        return ",".join(
            [f"b{s.id}.{s.version}" for s in slots]
            + [f"c{c.id}.{c.version}" for c in sorted(changes, key=lambda c: c.id)]
        )

    def room(self, cell: Cell) -> int | None:
        """칸에 교실이 비어 있으면 그룹 홈교실."""
        return cell.room_id if cell.room_id is not None else self.home_rooms.get(cell.group_id)

    def in_group(self, cell: Cell, group_id: int) -> bool:
        """그 그룹의 칸이거나, 그 그룹에 속한 분반·이동수업의 칸인지."""
        return cell.group_id == group_id or group_id in self.parents.get(cell.group_id, ())


def days_off(db: Session, start: dt.date, end: dt.date) -> dict[dt.date, str]:
    """기간 안의 공휴일과 방학 → 이름. 방학 중의 공휴일은 공휴일 이름을 쓴다."""
    off: dict[dt.date, str] = {}
    vacations = db.scalars(
        select(AcademicEvent).where(
            AcademicEvent.kind == EventKind.vacation,
            AcademicEvent.start_date <= end,
            AcademicEvent.end_date >= start,
        )
    )
    for v in vacations:
        off |= dict.fromkeys(days_between(max(start, v.start_date), min(end, v.end_date)), v.title)
    holidays = select(Holiday.date, Holiday.name).where(Holiday.date.between(start, end))
    off |= {day: name for day, name in db.execute(holidays)}
    return off


def _afterschool_periods(db: Session, term_ids: list[int]) -> dict[int, set[int]]:
    """학기 → 기본 교시표에 있는 방과후 교시. 이름이 겹치면 나중에 만든 교시표를 쓴다."""
    sets = dict(
        db.execute(
            select(PeriodSet.term_id, PeriodSet.id)
            .where(PeriodSet.name == "기본", PeriodSet.term_id.in_(term_ids))
            .order_by(PeriodSet.id)
        ).all()
    )
    numbers: dict[int, set[int]] = defaultdict(set)
    for set_id, number in db.execute(
        select(Period.period_set_id, Period.number).where(
            Period.period_set_id.in_(sets.values()), Period.number.in_(AFTERSCHOOL_PERIODS)
        )
    ):
        numbers[set_id].add(number)
    return {term_id: numbers[set_id] for term_id, set_id in sets.items()}


def load_schedule(db: Session, start: dt.date, end: dt.date) -> Schedule:
    s = Schedule()

    off = days_off(db, start, end)
    terms = db.scalars(
        select(Term)
        .where(Term.start_date <= end, Term.end_date >= start)
        .order_by(Term.start_date.desc(), Term.id.desc())
    ).all()
    term_slots = {t.id: list_slots(db, term_id=t.id) for t in terms}
    term_periods = _afterschool_periods(db, [t.id for t in terms])
    for day in days_between(start, end):
        if day in off:
            continue
        term = next((t for t in terms if t.start_date <= day <= t.end_date), None)
        if term is not None:
            s.slots[day] = term_slots[term.id]
            s.afterschool[day] = term_periods.get(term.id, set())

    for day, number in db.execute(
        select(DaySchedule.date, Period.number)
        .join(Period, Period.period_set_id == DaySchedule.period_set_id)
        .where(DaySchedule.date.between(start, end))
    ):
        s.periods.setdefault(day, set()).add(number)
    for day, numbers in s.periods.items():
        s.afterschool[day] = numbers

    for change in db.scalars(
        select(Change).where(Change.date.between(start, end)).order_by(Change.id)
    ):
        s.changes[change.date].append(change)
    for group_id, parent_id in db.execute(
        select(GroupParent.group_id, GroupParent.parent_group_id)
    ):
        s.parents[group_id].add(parent_id)
    s.home_rooms = {i: r for i, r in db.execute(select(Group.id, Group.home_room_id))}
    s.locks = list(db.scalars(select(SlotLock).order_by(SlotLock.id)))

    pairs = {c.swap_pair_id for cs in s.changes.values() for c in cs if c.swap_pair_id}
    if pairs:
        rows = db.execute(
            select(Change.swap_pair_id, func.count())
            .where(Change.swap_pair_id.in_(pairs))
            .group_by(Change.swap_pair_id)
        )
        s.swap_counts = {pair: n for pair, n in rows}
    return s
