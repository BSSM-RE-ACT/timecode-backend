"""개발·데모용 샘플 시간표 (가상 데이터). 실제 학교 시간표·교직원이 아니다.

- 2026-2학기, 1학년 1~4반 (학급 단위만), 정규 1~7교시, 월~금 35시간
- 샘플 주: 2026-11-16(월) ~ 11-20(금). 디자인 기준 "오늘"은 화 11/17, 기준 학급은 1학년 2반
- 그 주에 보강·교체·교실변경·휴강·행사 변경을 넣어 둔다
- 교사 이름은 지어낸 이름. 비로그인 응답에선 2번째 글자를 가린다(허○진)

build()는 DB 없이 데이터만 만든다 (id는 빈 DB에 넣었을 때의 id와 같게 1부터 매김).
DB에 넣는 건 scripts/seed_dev.py, 프론트 MSW 목 JSON은 같은 스크립트의 --export-mock.
"""

import datetime as dt
import random
from dataclasses import dataclass, field

from app.models.tables import ChangeScope, ChangeType

TERM_CODE = "2026-2"
TERM_START = dt.date(2026, 8, 17)
TERM_END = dt.date(2027, 2, 12)
SAMPLE_WEEK = dt.date(2026, 11, 16)  # 월요일
SAMPLE_TODAY = dt.date(2026, 11, 17)  # 화요일
SAMPLE_GROUP_CODE = "1-2"
MAX_PERIOD = 7
DAYS = 5

PERIOD_TIMES = [  # 샘플 교시표 (실제 학교 시간과 다를 수 있음)
    (dt.time(8, 40), dt.time(9, 30)),
    (dt.time(9, 40), dt.time(10, 30)),
    (dt.time(10, 40), dt.time(11, 30)),
    (dt.time(11, 40), dt.time(12, 30)),
    (dt.time(13, 30), dt.time(14, 20)),
    (dt.time(14, 30), dt.time(15, 20)),
    (dt.time(15, 30), dt.time(16, 20)),
]

CLASSES = ["1-1", "1-2", "1-3", "1-4"]
HOME_ROOMS = {code: f"{code}교실" for code in CLASSES}
SPECIAL_ROOMS = ["실습실1", "실습실2", "체육관", "음악실", "시청각실"]

# 과목: (주당 시수, 담당 교사들 — 반을 나눠 맡음, 교실 — None이면 반 교실)
# 실습실은 반마다 정해 둔다 (1·2반 실습실1, 3·4반 실습실2)
SUBJECTS: dict[str, tuple[int, list[str], str | None]] = {
    "국어": (4, ["김민준", "이서연"], None),
    "수학": (4, ["박지훈", "최유진"], None),
    "영어": (4, ["정하늘", "강도윤"], None),
    "한국사": (3, ["조수아"], None),
    "통합과학": (3, ["윤재원"], None),
    "통합사회": (3, ["장예린"], None),
    "체육": (2, ["임태호"], "체육관"),
    "음악": (2, ["한소희"], "음악실"),
    "프로그래밍": (6, ["오건우", "서지민"], "실습실"),
    "자료구조": (2, ["신동현"], "실습실"),
    "컴퓨터구조": (2, ["권나래"], None),
}
SPARE_TEACHERS = ["허윤진", "배성호"]  # 기본 수업 없음 → 보강 담당
LAB_BY_CLASS = {"1-1": "실습실1", "1-2": "실습실1", "1-3": "실습실2", "1-4": "실습실2"}
SEED_USER = ("seed@bssm.hs.kr", "샘플 데이터")
RANDOM_SEED = 20261117


@dataclass(frozen=True)
class SampleSlot:
    id: int
    weekday: int  # 1=월 ~ 5=금
    period_number: int
    subject_id: int
    room_id: int | None
    group_ids: tuple[int, ...]
    teacher_ids: tuple[int, ...]
    effective_from: dt.date = TERM_START
    effective_to: dt.date | None = None


@dataclass(frozen=True)
class SampleChange:
    id: int
    date: dt.date
    period_number: int | None
    scope: ChangeScope
    type: ChangeType
    group_id: int | None = None
    teacher_id: int | None = None
    subject_id: int | None = None
    new_teacher_id: int | None = None
    co_teacher_ids: tuple[int, ...] = ()
    room_id: int | None = None
    memo: str | None = None
    pair: int | None = None  # 교체 2건 묶음 번호

    @property
    def swap_pair_id(self) -> int | None:
        return self.pair


@dataclass
class SampleData:
    subjects: dict[int, str] = field(default_factory=dict)
    teachers: dict[int, str] = field(default_factory=dict)
    teacher_subjects: dict[int, list[str]] = field(default_factory=dict)
    rooms: dict[int, tuple[str, bool]] = field(default_factory=dict)  # id → (이름, 특별실)
    # id → (code, 이름, 홈교실 id)
    groups: dict[int, tuple[str, str, int]] = field(default_factory=dict)
    slots: list[SampleSlot] = field(default_factory=list)
    changes: list[SampleChange] = field(default_factory=list)

    def id_of(self, table: dict[int, object], name: str) -> int:
        for key, value in table.items():
            if (value[0] if isinstance(value, tuple) else value) == name:
                return key
        raise KeyError(name)

    def group_id(self, code: str) -> int:
        return self.id_of(self.groups, code)

    def slot_at(self, group_id: int, weekday: int, period: int) -> SampleSlot:
        return next(
            s
            for s in self.slots
            if group_id in s.group_ids and s.weekday == weekday and s.period_number == period
        )


def mask_teacher(name: str) -> str:
    """비로그인 표시용: 2번째 글자를 가린다 (허윤진 → 허○진)."""
    return name[:1] + "○" + name[2:] if len(name) >= 2 else name


def _reference(d: SampleData) -> None:
    for i, name in enumerate(SUBJECTS, 1):
        d.subjects[i] = name
    tid = 0
    for subject, (_, teachers, _) in SUBJECTS.items():
        for name in teachers:
            tid += 1
            d.teachers[tid] = name
            d.teacher_subjects[tid] = [subject]
    for name in SPARE_TEACHERS:
        tid += 1
        d.teachers[tid] = name
        d.teacher_subjects[tid] = []
    for rid, name in enumerate([*HOME_ROOMS.values(), *SPECIAL_ROOMS], 1):
        d.rooms[rid] = (name, name in SPECIAL_ROOMS)
    for i, code in enumerate(CLASSES, 1):
        grade, num = code.split("-")
        d.groups[i] = (code, f"{grade}학년 {num}반", d.id_of(d.rooms, HOME_ROOMS[code]))


def _lessons(d: SampleData, class_index: int, code: str) -> list[tuple[int, int, int | None]]:
    """한 반의 주간 수업 목록 (과목, 교사, 교실)."""
    out = []
    for subject, (hours, teachers, room) in SUBJECTS.items():
        # 교사가 2명이면 1·2반 / 3·4반으로 나눠 맡는다
        teacher = teachers[class_index * len(teachers) // len(CLASSES)]
        room_name = LAB_BY_CLASS[code] if room == "실습실" else room
        room_id = d.id_of(d.rooms, room_name) if room_name else None
        out += [(d.id_of(d.subjects, subject), d.id_of(d.teachers, teacher), room_id)] * hours
    return out


def _timetable(d: SampleData) -> None:
    """교사·특별실이 겹치지 않게 반마다 35칸을 채운다. 같은 과목은 하루 2시간까지."""
    rng = random.Random(RANDOM_SEED)
    cells = [(w, p) for w in range(1, DAYS + 1) for p in range(1, MAX_PERIOD + 1)]
    for _ in range(500):
        busy: set[tuple[str, int, int, int]] = set()
        placed: dict[tuple[int, int, int], tuple[int, int, int | None]] = {}
        ok = True
        for ci, code in enumerate(CLASSES):
            gid = d.group_id(code)
            lessons = _lessons(d, ci, code)
            # 시수가 많은 과목부터 놓아야 막히지 않는다
            rng.shuffle(lessons)
            lessons.sort(key=lambda x: -sum(1 for y in lessons if y[0] == x[0]))
            free = cells[:]
            for subject_id, teacher_id, room_id in lessons:
                rng.shuffle(free)
                spot = next(
                    (
                        (w, p)
                        for w, p in free
                        if ("t", teacher_id, w, p) not in busy
                        and (room_id is None or ("r", room_id, w, p) not in busy)
                        and sum(
                            1
                            for (g, w2, _), v in placed.items()
                            if g == gid and w2 == w and v[0] == subject_id
                        )
                        < 2
                    ),
                    None,
                )
                if spot is None:
                    ok = False
                    break
                free.remove(spot)
                w, p = spot
                busy.add(("t", teacher_id, w, p))
                if room_id is not None:
                    busy.add(("r", room_id, w, p))
                placed[(gid, w, p)] = (subject_id, teacher_id, room_id)
            if not ok:
                break
        if ok:
            for i, ((gid, w, p), (s, t, r)) in enumerate(sorted(placed.items()), 1):
                d.slots.append(SampleSlot(i, w, p, s, r, (gid,), (t,)))
            return
    raise RuntimeError("샘플 시간표를 만들지 못했습니다")


def _teacher_free(d: SampleData, teacher_id: int, weekday: int, period: int) -> bool:
    return not any(
        teacher_id in s.teacher_ids and s.weekday == weekday and s.period_number == period
        for s in d.slots
    )


def _changes(d: SampleData) -> None:
    """샘플 주의 변경. 1학년 2반 중심 + 교사 출장 1건 + 전교 행사 1건."""
    g2 = d.group_id(SAMPLE_GROUP_CODE)
    mon, tue, wed, thu, fri = (SAMPLE_WEEK + dt.timedelta(days=i) for i in range(5))
    spare1, spare2 = (d.id_of(d.teachers, n) for n in SPARE_TEACHERS)
    out: list[SampleChange] = []

    def add(**kw: object) -> None:
        out.append(SampleChange(id=len(out) + 1, **kw))  # type: ignore[arg-type]

    # 월: 국어(김민준) 선생님 종일 출장 → 배성호 보강 (1·2반 모두 영향)
    kim = d.id_of(d.teachers, "김민준")
    add(
        date=mon,
        period_number=None,
        scope=ChangeScope.teacher,
        type=ChangeType.substitute,
        teacher_id=kim,
        new_teacher_id=spare2,
        memo="출장",
    )

    # 화(오늘) 3교시: 1-2 보강 → 허윤진
    s = d.slot_at(g2, 2, 3)
    add(
        date=tue,
        period_number=3,
        scope=ChangeScope.group,
        type=ChangeType.substitute,
        group_id=g2,
        teacher_id=s.teacher_ids[0],
        new_teacher_id=spare1,
        memo="연수",
    )

    # 화 5교시 ↔ 목 2교시 교체 (1-2). 서로 그 시간에 비어 있는 교사·반 교실 수업끼리
    a, b = _swap_pair(d, g2, (2, 5), (4, 2))
    for (day, slot), other in ((a, b[1]), (b, a[1])):
        add(
            date=day,
            period_number=slot.period_number,
            scope=ChangeScope.group,
            type=ChangeType.swap,
            group_id=g2,
            teacher_id=slot.teacher_ids[0],
            subject_id=other.subject_id,
            new_teacher_id=other.teacher_ids[0],
            pair=1,
        )

    # 수 4교시: 1-2 교실변경 → 시청각실
    add(
        date=wed,
        period_number=4,
        scope=ChangeScope.group,
        type=ChangeType.room,
        group_id=g2,
        room_id=d.id_of(d.rooms, "시청각실"),
        memo="교실 공사",
    )

    # 목 7교시: 1-2 휴강
    add(
        date=thu,
        period_number=7,
        scope=ChangeScope.group,
        type=ChangeType.cancel,
        group_id=g2,
        memo="담임 상담 주간",
    )

    # 금 6·7교시: 전교 행사
    for p in (6, 7):
        add(
            date=fri,
            period_number=p,
            scope=ChangeScope.all,
            type=ChangeType.event,
            memo="진로 특강 (강당)",
        )
    d.changes = out


def _swap_pair(
    d: SampleData, gid: int, first: tuple[int, int], second: tuple[int, int]
) -> tuple[tuple[dt.date, SampleSlot], tuple[dt.date, SampleSlot]]:
    """first(요일,교시)에서 출발해 second 근처에서 서로 바꿀 수 있는 칸을 찾는다."""
    (w1, near1), (w2, near2) = first, second

    def near(p: int) -> list[int]:
        # 화 3교시는 보강 칸이라 뺀다
        return sorted((x for x in range(1, MAX_PERIOD + 1) if x != 3), key=lambda x: abs(x - p))

    day = SAMPLE_WEEK - dt.timedelta(days=1)
    for p1 in near(near1):
        s1 = d.slot_at(gid, w1, p1)
        for p2 in near(near2):
            s2 = d.slot_at(gid, w2, p2)
            if (
                s2.subject_id != s1.subject_id
                and s1.room_id is None
                and s2.room_id is None
                and _teacher_free(d, s2.teacher_ids[0], w1, p1)
                and _teacher_free(d, s1.teacher_ids[0], w2, p2)
            ):
                return (day + dt.timedelta(days=w1), s1), (day + dt.timedelta(days=w2), s2)
    raise RuntimeError("교체할 칸을 찾지 못했습니다")


def build() -> SampleData:
    d = SampleData()
    _reference(d)
    _timetable(d)
    _changes(d)
    return d
