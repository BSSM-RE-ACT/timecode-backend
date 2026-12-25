"""엑셀 셀 내용 만들기. 학교마다 다른 시간표 표기를 흉내 낸다."""

import random

from ml.sentences import Piece, pick, say
from ml.words import SHORT_SUBJECTS, person, room, subject

FULL_DAYS = [("월", "MON"), ("화", "TUE"), ("수", "WED"), ("목", "THU"), ("금", "FRI")]


def day(r: random.Random) -> list[Piece]:
    ko, en = r.choice(FULL_DAYS)
    text = pick(r, ko, ko, ko + "요일", ko + "요일", en, en.title(), f"({ko})", f"{ko} ")
    out: list[Piece] = [(text, "DAY")]
    if r.random() < 0.12:
        out += [(pick(r, " ", "\n", "("), ""), (f"{r.randint(1, 12)}/{r.randint(1, 31)}", "")]
    return out


def period(r: random.Random) -> list[Piece]:
    n = r.randint(1, 7)
    out: list[Piece] = [
        (
            pick(
                r,
                str(n),
                str(n),
                f"{n}교시",
                f"{n}교시",
                f"제{n}교시",
                f"{n}교",
                f"{n} 교시",
                f"{n}.0",
            ),
            "PERIOD",
        )
    ]
    if r.random() < 0.25:
        h = 8 + n
        sep = say(r, "~| ~ |-| - ")
        out += [
            (pick(r, "\n", " ", "\n("), ""),
            (f"{h:02}:{r.choice([0, 10, 30, 40])}{sep}{h + 1:02}:{r.choice([20, 30])}", ""),
        ]
    return out


def group(r: random.Random) -> list[Piece]:
    g, c = r.randint(1, 3), r.randint(1, 8)
    return [
        (
            pick(
                r,
                f"{g}-{c}",
                f"{g}-{c}",
                f"{g}학년 {c}반",
                f"{g}학년{c}반",
                f"{g}-{c}반",
                f"{g}{c:02}",
                f"{g}{c:02}반",
                f"{g}의{c}",
                f"{g}/{c}",
            ),
            "GROUP",
        )
    ]


def course(r: random.Random) -> list[Piece]:
    return [(r.choice(SHORT_SUBJECTS) if r.random() < 0.15 else subject(r), "SUBJECT")]


def teacher(r: random.Random) -> list[Piece]:
    first = person(r)
    out: list[Piece] = [(first, "TEACHER")]
    if r.random() < 0.08:
        out += [(say(r, ",|, |/|·"), ""), (person(r), "TEACHER")]
    if r.random() < 0.12:
        out.append((say(r, " 선생님|T|(T)| 교사|쌤"), ""))
    return out


def place(r: random.Random) -> list[Piece]:
    return [(room(r), "ROOM")]


def wrap(r: random.Random, inner: list[Piece]) -> list[Piece]:
    """앞의 것과 나누는 방법: 줄바꿈, 괄호, 빗금 등"""
    left, right = r.choice(
        [
            ("\n", ""),
            ("\n", ""),
            ("(", ")"),
            (" (", ")"),
            ("/", ""),
            (" ", ""),
            (" - ", ""),
            ("\n(", ")"),
            ("_", ""),
            ("[", "]"),
            (" / ", ""),
        ]
    )
    return [(left, ""), *inner, (right, "")]


TITLES = [
    "학년도 {}학기 시간표",
    " 학급별 시간표",
    " 시간표",
    " 주간 시간표",
    " 수업 시간표",
    " 담임",
    " 전체 시간표",
    " 교사별 시간표",
    " 개인 시간표",
]
NOISE = """점심시간 점심 조회 종례 쉬는시간 청소 비고 계 합계 시수 총계 구분 요일 교시 학년 반 과목 교사 교실 담당 담임 시간 학급 이름 순번 번호 부산소프트웨어마이스터고등학교 적용일 작성자 일과 중식 석식
학기 시작일 종료일 - . X x / 없음 · ※ ★ 월수금 확인 결재 교무부 1학기 2학기 방과후 야자 정규수업 수업시간 담당교사 과목명 교과목 요일/교시 교시/요일""".split()


REMARKS = """변경될 수 있음|교실은 별도 표시|3월 2일부터 적용|실습은 실습실에서 진행|체육은 체육관에서 합니다|담당 교사에게 문의하세요|수업 시간은 50분입니다
매주 바뀔 수 있습니다|동아리 활동은 격주로 운영|교과서를 준비해 주세요|창체 시간은 학년별로 다릅니다|교무부로 연락 바랍니다|이 표는 임시 시간표입니다""".replace(
    "\n", "|"
).split("|")


def noise(r: random.Random) -> list[Piece]:
    kind = r.random()
    if kind < 0.55:
        return [(r.choice(NOISE), "")]
    if kind < 0.7:
        return [
            (
                f"{r.randint(8, 16):02}:{r.choice([0, 10, 20, 40]):02}~{r.randint(9, 17):02}:{r.choice([30, 50])}",
                "",
            )
        ]
    if kind < 0.8:
        return [(f"{r.choice([2026, 2027])}{pick(r, '학년도', '-', '.')} {r.randint(1, 2)}", "")]
    if kind < 0.9:
        return [(pick(r, "※ ", "* ", "", "- ", "참고: ") + r.choice(REMARKS), "")]
    return [(f"{r.randint(8, 40)}{pick(r, '시간', '명', '')}", "")]


def title(r: random.Random) -> list[Piece]:
    text = r.choice(TITLES).format(r.randint(1, 2))
    if text.startswith("학년도"):
        text = f"{r.choice([2026, 2027])}{text}"
        return [(text + " ", ""), *(group(r) if r.random() < 0.6 else [])]
    who = teacher(r)[:1] if r.random() < 0.4 else group(r)
    return [*who, (text, "")]


def lesson(r: random.Random) -> list[Piece]:
    kind = r.random()
    if kind < 0.25:
        return course(r)
    if kind < 0.6:
        out = [*course(r), *wrap(r, teacher(r))]
        return out + (wrap(r, place(r)) if r.random() < 0.35 else [])
    if kind < 0.7:
        return [*course(r), *wrap(r, place(r))]
    if kind < 0.85:  # 교사별 시간표
        out = [*group(r), *wrap(r, course(r))]
        return out + (wrap(r, place(r)) if r.random() < 0.3 else [])
    if kind < 0.93:
        return [*teacher(r), *wrap(r, course(r))]
    return [*course(r), *wrap(r, group(r))]


def compact(r: random.Random) -> list[Piece]:
    """월1, 화3교시처럼 요일과 교시가 붙은 머리글"""
    n = r.randint(1, 7)
    return [
        (r.choice("월화수목금"), "DAY"),
        (pick(r, "", "", " ", "-", "\n"), ""),
        (pick(r, f"{n}", f"{n}교시"), "PERIOD"),
    ]


MAKERS = (day, period, group, teacher, place, noise, title, lesson, compact)
WEIGHTS = (8, 9, 9, 13, 8, 10, 6, 32, 5)


def example(r: random.Random) -> tuple[str, list[str]]:
    pieces = r.choices(MAKERS, WEIGHTS)[0](r)
    if r.random() < 0.05:
        pieces = [(" ", ""), *pieces, (" ", "")]
    chars, tags = [], []
    for text, tag in pieces:
        text = text.rstrip() if tag else text
        for i, ch in enumerate(text):
            chars.append(ch)
            tags.append(f"{'B' if i == 0 else 'I'}-{tag}" if tag else "O")
    return "".join(chars), tags
