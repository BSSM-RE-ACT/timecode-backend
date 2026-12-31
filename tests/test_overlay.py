"""덮어쓰기 우선순위 단위 테스트 — DB 없이 순수 함수만 검사한다."""

import datetime as dt
from dataclasses import dataclass, field
from itertools import count

from app.models.tables import ChangeScope, ChangeType
from app.services.overlay import CellStatus, base_cells, resolve_day

MON = dt.date(2099, 3, 2)  # 월요일
TUE = dt.date(2099, 3, 3)
G1, G2, MAJOR = 1, 2, 10  # 1-1반, 1-2반, 1-1반 소속 전공 분반
KIM, LEE, PARK = 100, 101, 102
MATH, KOREAN, ENGLISH = 200, 201, 202
ROOM_A, ROOM_B = 300, 301

_ids = count(1)


@dataclass
class Slot:
    period_number: int
    subject_id: int
    group_ids: list[int]
    teacher_ids: list[int] = field(default_factory=list)
    weekday: int = 1
    room_id: int | None = None
    effective_from: dt.date = dt.date(2099, 3, 1)
    effective_to: dt.date | None = None
    id: int = field(default_factory=lambda: next(_ids))


@dataclass
class Chg:
    type: ChangeType
    scope: ChangeScope = ChangeScope.all
    period_number: int | None = None
    group_id: int | None = None
    teacher_id: int | None = None
    subject_id: int | None = None
    new_teacher_id: int | None = None
    co_teacher_ids: tuple[int, ...] = ()
    room_id: int | None = None
    memo: str | None = None
    swap_pair_id: object | None = None
    date: dt.date = MON
    id: int = field(default_factory=lambda: next(_ids))


def _by_key(cells):
    return {(c.period_number, c.group_id): c for c in cells}


# ---------- 기본 시간표 ----------
def test_base_only_weekday_and_effective_range() -> None:
    slots = [
        Slot(1, MATH, [G1], [KIM]),
        Slot(2, KOREAN, [G1], weekday=2),  # 화요일 칸
        Slot(3, ENGLISH, [G1], effective_to=dt.date(2099, 3, 1)),  # 이미 끝남
        Slot(4, ENGLISH, [G1], effective_from=dt.date(2099, 3, 9)),  # 아직 시작 전
    ]
    cells = resolve_day(MON, slots, [])
    assert [(c.period_number, c.subject_id, c.status) for c in cells] == [
        (1, MATH, CellStatus.normal)
    ]
    assert [c.period_number for c in resolve_day(TUE, slots, [])] == [2]


def test_combined_class_expands_per_group() -> None:
    cells = _by_key(resolve_day(MON, [Slot(1, MATH, [G2, G1], [LEE, KIM])], []))
    assert set(cells) == {(1, G1), (1, G2)}
    assert cells[(1, G1)].teacher_ids == (KIM, LEE)


def test_overlapping_base_latest_effective_from_wins() -> None:
    old = Slot(1, MATH, [G1], effective_from=dt.date(2099, 3, 1))
    new = Slot(1, KOREAN, [G1], effective_from=dt.date(2099, 3, 2))
    assert base_cells([new, old], MON)[(1, G1)].base_slot_id == new.id
    # 시작일이 같으면 나중에 만든(id 큰) 칸
    same = Slot(1, ENGLISH, [G1], effective_from=dt.date(2099, 3, 2))
    assert base_cells([same, old, new], MON)[(1, G1)].subject_id == ENGLISH


# ---------- 변경 종류별 ----------
def test_cancel_event_room() -> None:
    slots = [Slot(p, MATH, [G1], [KIM], room_id=ROOM_A) for p in (1, 2, 3)]
    changes = [
        Chg(ChangeType.cancel, ChangeScope.group, 1, group_id=G1),
        Chg(ChangeType.event, ChangeScope.group, 2, group_id=G1, memo="체육대회"),
        Chg(ChangeType.room, ChangeScope.group, 3, group_id=G1, room_id=ROOM_B),
    ]
    c = _by_key(resolve_day(MON, slots, changes))
    assert c[(1, G1)].status == CellStatus.cancelled
    assert (c[(2, G1)].status, c[(2, G1)].memo) == (CellStatus.event, "체육대회")
    assert (c[(3, G1)].status, c[(3, G1)].room_id) == (CellStatus.changed, ROOM_B)
    assert c[(3, G1)].subject_id == MATH  # 교실만 바뀜


def test_substitute_replaces_only_named_teacher_in_team_teaching() -> None:
    slots = [Slot(1, MATH, [G1], [KIM, LEE])]
    sub = Chg(ChangeType.substitute, ChangeScope.teacher, 1, teacher_id=KIM, new_teacher_id=PARK)
    cell = resolve_day(MON, slots, [sub])[0]
    assert cell.teacher_ids == (LEE, PARK)
    assert cell.change_ids == (sub.id,)


def test_substitute_without_teacher_id_takes_whole_class() -> None:
    slots = [Slot(1, MATH, [G1], [KIM, LEE])]
    sub = Chg(ChangeType.substitute, ChangeScope.group, 1, group_id=G1, new_teacher_id=PARK)
    assert resolve_day(MON, slots, [sub])[0].teacher_ids == (PARK,)


def test_swap_pair_moves_classes() -> None:
    slots = [Slot(1, MATH, [G1], [KIM]), Slot(2, KOREAN, [G1], [LEE])]
    pair = [
        Chg(ChangeType.swap, ChangeScope.group, 1, group_id=G1, teacher_id=KIM,
            subject_id=KOREAN, new_teacher_id=LEE),
        Chg(ChangeType.swap, ChangeScope.group, 2, group_id=G1, teacher_id=LEE,
            subject_id=MATH, new_teacher_id=KIM),
    ]  # fmt: skip
    c = _by_key(resolve_day(MON, slots, pair))
    assert (c[(1, G1)].subject_id, c[(1, G1)].teacher_ids) == (KOREAN, (LEE,))
    assert (c[(2, G1)].subject_id, c[(2, G1)].teacher_ids) == (MATH, (KIM,))


def test_lesson_added_to_cancelled_cell_uses_own_room() -> None:
    """휴강한 칸에 새 수업을 넣으면 원래 수업의 특별실이 아니라 홈교실(None)에서 한다."""
    slots = [Slot(1, MATH, [G1], [KIM], room_id=ROOM_A)]
    off = Chg(ChangeType.cancel, ChangeScope.group, 1, group_id=G1)
    add = Chg(ChangeType.substitute, ChangeScope.group, 1, group_id=G1,
              subject_id=ENGLISH, new_teacher_id=PARK)  # fmt: skip
    assert resolve_day(MON, slots, [off, add])[0].room_id is None
    # 휴강이 아니면 과목을 바꿔도 교실은 그대로다
    assert resolve_day(MON, slots, [add])[0].room_id == ROOM_A


def test_change_on_empty_period_adds_cell() -> None:
    sub = Chg(ChangeType.substitute, ChangeScope.group, 5, group_id=G1,
              subject_id=ENGLISH, new_teacher_id=PARK)  # fmt: skip
    cell = resolve_day(MON, [], [sub])[0]
    assert (cell.period_number, cell.subject_id, cell.teacher_ids) == (5, ENGLISH, (PARK,))
    assert cell.base_slot_id is None
    # 과목 없는 휴강·교실변경은 빈 자리에 칸을 만들지 않는다
    assert resolve_day(MON, [], [Chg(ChangeType.cancel, ChangeScope.group, 5, group_id=G1)]) == []


# ---------- 범위 ----------
def test_scope_matching() -> None:
    slots = [Slot(1, MATH, [G1], [KIM]), Slot(1, KOREAN, [G2], [LEE]), Slot(2, MATH, [G1], [KIM])]
    changes = [Chg(ChangeType.cancel, ChangeScope.teacher, teacher_id=KIM)]  # 김선생 종일 휴강
    c = _by_key(resolve_day(MON, slots, changes))
    assert c[(1, G1)].status == c[(2, G1)].status == CellStatus.cancelled
    assert c[(1, G2)].status == CellStatus.normal


def test_class_change_reaches_child_group() -> None:
    slots = [Slot(1, MATH, [MAJOR]), Slot(1, KOREAN, [G2])]
    trip = Chg(ChangeType.event, ChangeScope.group, group_id=G1, memo="현장체험")
    c = _by_key(resolve_day(MON, slots, [trip], parents={MAJOR: [G1]}))
    assert c[(1, MAJOR)].status == CellStatus.event
    assert c[(1, G2)].status == CellStatus.normal


def test_other_dates_ignored() -> None:
    slots = [Slot(1, MATH, [G1])]
    other = Chg(ChangeType.cancel, date=TUE)
    assert resolve_day(MON, slots, [other])[0].status == CellStatus.normal


# ---------- 우선순위 ----------
def test_school_wide_beats_narrow_scope() -> None:
    """명세 4장: 전교(all) 변경이 반 변경보다 우선. 먼저 등록됐어도 이긴다."""
    slots = [Slot(1, MATH, [G1], [KIM]), Slot(1, MATH, [G2], [KIM])]
    event = Chg(ChangeType.event, memo="개교기념 행사")
    sub = Chg(ChangeType.substitute, ChangeScope.group, 1, group_id=G1, new_teacher_id=PARK)
    c = _by_key(resolve_day(MON, slots, [sub, event]))
    assert c[(1, G1)].status == CellStatus.event
    assert c[(1, G1)].change_ids == (sub.id, event.id)
    assert c[(1, G2)].status == CellStatus.event


def test_teacher_scope_beats_group_scope() -> None:
    """명세 4장: teacher > group. 반 교실변경 뒤에 등록돼도 교사 휴강이 이긴다."""
    slots = [Slot(1, MATH, [G1], [KIM])]
    trip = Chg(ChangeType.cancel, ChangeScope.teacher, 1, teacher_id=KIM)
    room = Chg(ChangeType.room, ChangeScope.group, 1, group_id=G1, room_id=ROOM_B)
    cell = resolve_day(MON, slots, [trip, room])[0]
    assert cell.status == CellStatus.cancelled
    assert cell.change_ids == (room.id, trip.id)


def test_specific_period_beats_all_day() -> None:
    slots = [Slot(1, MATH, [G1]), Slot(2, MATH, [G1])]
    all_day = Chg(ChangeType.cancel, ChangeScope.group, group_id=G1)
    p2_room = Chg(ChangeType.room, ChangeScope.group, 2, group_id=G1, room_id=ROOM_B)
    c = _by_key(resolve_day(MON, slots, [p2_room, all_day]))
    assert c[(1, G1)].status == CellStatus.cancelled
    assert (c[(2, G1)].status, c[(2, G1)].room_id) == (CellStatus.changed, ROOM_B)


def test_same_priority_later_registration_wins() -> None:
    slots = [Slot(1, MATH, [G1])]
    first = Chg(ChangeType.room, ChangeScope.group, 1, group_id=G1, room_id=ROOM_A)
    second = Chg(ChangeType.room, ChangeScope.group, 1, group_id=G1, room_id=ROOM_B)
    assert resolve_day(MON, slots, [second, first])[0].room_id == ROOM_B


def test_changes_stack_when_fields_differ() -> None:
    """보강(교사)과 교실변경(교실)은 서로 다른 값을 바꾸니 둘 다 남는다."""
    slots = [Slot(1, MATH, [G1], [KIM], room_id=ROOM_A)]
    changes = [
        Chg(ChangeType.substitute, ChangeScope.teacher, 1, teacher_id=KIM, new_teacher_id=PARK),
        Chg(ChangeType.room, ChangeScope.group, 1, group_id=G1, room_id=ROOM_B),
    ]
    cell = resolve_day(MON, slots, changes)[0]
    assert (cell.teacher_ids, cell.room_id) == ((PARK,), ROOM_B)


def test_day_off_wins_over_everything() -> None:
    slots = [Slot(1, MATH, [G1])]
    sub = Chg(ChangeType.substitute, ChangeScope.group, 1, group_id=G1, new_teacher_id=PARK)
    assert resolve_day(MON, slots, [sub], day_off=True) == []


def test_result_sorted_by_period_then_group() -> None:
    slots = [Slot(2, MATH, [G2]), Slot(1, MATH, [G2]), Slot(2, MATH, [G1])]
    keys = [(c.period_number, c.group_id) for c in resolve_day(MON, slots, [])]
    assert keys == [(1, G2), (2, G1), (2, G2)]


def test_paired_cancel_is_a_move_only_in_regular_periods() -> None:
    """정규 교시의 묶인 휴강은 옮긴 자리, 방과후는 두 교시를 같이 휴강한 것."""
    slots = [Slot(p, MATH, [G1], [KIM]) for p in (2, 8)]
    cancel = [
        Chg(ChangeType.cancel, ChangeScope.group, p, group_id=G1, swap_pair_id="pair")
        for p in (2, 8)
    ]
    assert [c.moved_away for c in resolve_day(MON, slots, cancel)] == [True, False]


# ---------- 교체한 뒤의 교사 단위 변경 ----------
def test_teacher_change_follows_swapped_lesson() -> None:
    """1·2교시를 맞바꾼 뒤 김선생이 출장을 가면, 옮긴 자리(2교시)의 수업이 빠진다."""
    slots = [Slot(1, MATH, [G1], [KIM]), Slot(2, KOREAN, [G1], [LEE])]
    swap = [
        Chg(ChangeType.swap, ChangeScope.group, 1, G1, subject_id=KOREAN, new_teacher_id=LEE),
        Chg(ChangeType.swap, ChangeScope.group, 2, G1, subject_id=MATH, new_teacher_id=KIM),
    ]
    trip = Chg(ChangeType.cancel, ChangeScope.teacher, teacher_id=KIM)
    c = _by_key(resolve_day(MON, slots, [trip, *swap]))
    assert (c[(1, G1)].status, c[(1, G1)].teacher_ids) == (CellStatus.changed, (LEE,))
    assert c[(2, G1)].status == CellStatus.cancelled


def test_teacher_change_skips_covered_and_moved_lessons() -> None:
    """보강을 세운 수업은 출장 때문에 빠지지 않고, 수업을 옮겨 빈 자리에는 보강이 붙지 않는다."""
    slots = [Slot(1, MATH, [G1], [KIM]), Slot(2, MATH, [G1], [KIM])]
    changes = [
        Chg(ChangeType.cancel, ChangeScope.teacher, 1, teacher_id=KIM),
        Chg(ChangeType.substitute, ChangeScope.group, 1, G1, new_teacher_id=PARK),
        Chg(ChangeType.cancel, ChangeScope.group, 2, G1, swap_pair_id="pair"),
        Chg(ChangeType.substitute, ChangeScope.teacher, 2, teacher_id=KIM, new_teacher_id=LEE),
    ]
    c = _by_key(resolve_day(MON, slots, changes))
    assert (c[(1, G1)].status, c[(1, G1)].teacher_ids) == (CellStatus.changed, (PARK,))
    assert c[(2, G1)].status == CellStatus.cancelled


def test_two_teacher_changes_use_same_teachers() -> None:
    """김선생 종일 휴강과 1교시 보강이 같이 있으면 1교시는 보강이다 (특정 교시 > 종일)."""
    slots = [Slot(1, MATH, [G1], [KIM]), Slot(2, MATH, [G1], [KIM])]
    changes = [
        Chg(ChangeType.substitute, ChangeScope.teacher, 1, teacher_id=KIM, new_teacher_id=PARK),
        Chg(ChangeType.cancel, ChangeScope.teacher, teacher_id=KIM),
    ]
    c = _by_key(resolve_day(MON, slots, changes))
    assert c[(1, G1)].teacher_ids == (PARK,) and c[(1, G1)].has_lesson
    assert c[(2, G1)].status == CellStatus.cancelled
