"""변경 등록 문장 만들기. 문장은 (글자, 꼬리표) 조각을 이어 붙여 만들고 꼬리표가 정답이 된다."""

import random

from app.ai.labels import INTENTS
from ml.words import EVENTS, REASONS, person, room, subject

Piece = tuple[str, str]  # (글자, 꼬리표). 꼬리표가 ""이면 뜻 없는 말
DAYS = "월화수목금"


def pick(r: random.Random, *options: str) -> str:
    return r.choice(options)


def say(r: random.Random, options: str) -> str:
    """'|'로 나눈 말 중 하나"""
    return r.choice(options.split("|"))


def date(r: random.Random) -> str:
    kind = r.random()
    m, d = r.randint(1, 12), r.randint(1, 31)
    day = r.choice(DAYS)
    if kind < 0.3:
        return say(r, "오늘|내일|내일|모레|내일모레|글피|낼|금일|명일")
    if kind < 0.6:
        week = say(r, "||이번주 |이번 주 |다음주 |다음 주 |담주 |다다음주 |차주 |금주 ")
        return week + day + say(r, "요일|요일|요일|욜|") if week else day + pick(r, "요일", "욜")
    if kind < 0.95:
        text = pick(
            r,
            f"{m}/{d}",
            f"{m}월 {d}일",
            f"{m}월{d}일",
            f"{m}.{d}",
            f"{d}일",
            f"{m}-{d}",
            f"{m:02}/{d:02}",
            f"{m}. {d}.",
        )
        return text + (pick(r, f"({day})", f" {day}요일", f" ({day})") if r.random() < 0.2 else "")
    return f"{r.choice([2026, 2027])}-{m:02}-{d:02}"


def dates(r: random.Random) -> str:
    if r.random() < 0.06:
        d = r.randint(1, 27)
        m = r.randint(1, 12)
        return pick(
            r,
            f"{m}/{d}~{m}/{d + 2}",
            f"{m}월 {d}일부터 {d + 1}일",
            f"{m}/{d}부터 {m}/{d + 1}",
            f"{r.choice('월화')}요일부터 {r.choice('수목금')}요일",
            f"{d}~{d + 2}일",
        )
    return date(r)


def period(r: random.Random, single: bool = False) -> str:
    n = r.randint(1, 7)
    if single or r.random() < 0.65:
        return pick(r, f"{n}교시", f"{n}교시", f"{n}교시", f"{n} 교시", f"{n}교")
    a = r.randint(1, 6)
    b = r.randint(a + 1, 7)
    return (
        pick(
            r,
            f"{a},{b}교시",
            f"{a}, {b}교시",
            f"{a}~{b}교시",
            f"{a}-{b}교시",
            f"{a}교시부터 {b}교시",
            f"{a}·{b}교시",
            f"{a}교시~{b}교시",
            "하루종일",
            "하루 종일",
            "종일",
            "전교시",
            "오전",
            "오후",
            "오전 수업",
            "오후 수업",
            f"{a}{b}교시",
            f"{a}교시 {b}교시",
        )
        .replace("오전 수업", "오전")
        .replace("오후 수업", "오후")
    )


def group(r: random.Random, wide: bool = False) -> str:
    g, c = r.randint(1, 3), r.randint(1, 6)
    if wide and r.random() < 0.55:
        return pick(
            r,
            "전교생",
            "전교",
            "전체 학년",
            "전 학년",
            "모든 반",
            "전체 반",
            f"{g}학년",
            f"{g}학년",
            f"{g}학년 전체",
            f"{g}학년 전 반",
        )
    return pick(
        r,
        f"{g}학년 {c}반",
        f"{g}학년 {c}반",
        f"{g}학년{c}반",
        f"{g}-{c}",
        f"{g}-{c}",
        f"{g}-{c}반",
        f"{g}의 {c}",
        f"{g}의{c}",
        f"{g}{c:02}",
        f"{g}-{c}, {g}-{c % 6 + 1}",
    )


def teacher(r: random.Random, tag: str = "TEACHER") -> list[Piece]:
    name = person(r)
    title = say(r, " 선생님| 선생님|선생님|쌤|쌤| 쌤| 교사|샘| T|T||")
    kind = r.random()
    if title.strip() and kind < 0.15:
        name = name[0]  # 김 선생님
    elif title.strip() and kind < 0.22 and len(name) > 2:
        name = name[1:]  # 민준쌤
    return [(name, tag), (title, "")]


def join(r: random.Random, parts: list[list[Piece]]) -> list[Piece]:
    """조각들을 띄어쓰기나 쉼표로 잇는다."""
    out: list[Piece] = []
    for i, part in enumerate(parts):
        if i:
            out.append((say(r, " | | | | |, |  | / "), ""))
        out += part
    return out


def tail(r: random.Random) -> str:
    return say(
        r,
        "|| 부탁드려요| 부탁드립니다| 해주세요| 해줘| 처리해줘| 등록해줘| 등록| 좀|요|입니다| 넣어줘| 할게요| 해 주세요|.|!| 처리 부탁| ㅠㅠ| 가능할까요?| 됩니다",
    )


def where(r: random.Random, need: str = "", maybe: str = "") -> list[list[Piece]]:
    """날짜·교시·학급·과목·교사 조각을 섞어서 만든다. 늘 있는 것은 need, 가끔 있는 것은 maybe."""
    make = {
        "D": lambda: [(dates(r), "DATE"), (say(r, "||에|은|날|까지"), "")],
        "P": lambda: [
            (period(r), "PERIOD"),
            (say(r, "||에|는|에는|까지| 수업| 때"), ""),
        ],
        "G": lambda: [
            (group(r), "GROUP"),
            (say(r, "||| 수업|은|는|이| 애들| 학생들"), ""),
        ],
        "S": lambda: [
            (subject(r), "SUBJECT"),
            (say(r, "||| 수업| 시간|는|을"), ""),
        ],
        "T": lambda: teacher(r),
    }
    keys = list(need) + [k for k in maybe if r.random() < 0.5]
    if r.random() < 0.5:
        r.shuffle(keys)
    else:
        keys.sort(key="DPGST".index)
    return [make[k]() for k in keys]


def reason(r: random.Random) -> list[Piece]:
    return [(r.choice(REASONS), "REASON")]


def substitute(r: random.Random) -> list[Piece]:
    kind = r.random()
    if kind < 0.4:  # 결근만 말함
        middle = say(r, "이 |께서 |은 | | | |가 |는 |님 ")
        why = reason(r) + [
            (
                say(
                    r,
                    "|이에요|이야|이래| 가셔| 가요| 갑니다|이라| 때문에|으로|이라서| 가신대|입니다| 중|인데| 가셔서| 있어서| 참석하셔서| 참석| 들어가셔서| 다녀오셔서",
                ),
                "",
            )
        ]
        if r.random() < 0.18:
            why = [
                (
                    say(
                        r,
                        "안 나오셔|못 나오신대|안 계셔|자리 비우셔|부재|결근|못 오신대|안 나와|아프셔서 못 와|쉬신대|빠지셔",
                    ),
                    "",
                )
            ]
        ask = say(
            r,
            "|| 보강 잡아줘| 보강 구해줘|, 보강 부탁| 대신 들어갈 사람 찾아줘| 보강 필요해| 대강 필요| 보강 넣어줘|. 보강 선생님 찾아줘| 빈 선생님 있어?| 누가 들어갈 수 있어?| 수업 채워줘| 보강 처리| 수업이 비어요| 자리가 비어요| 들어가실 분 계신가요?| 들어가 주실 분 구해요",
        )
        parts = [*where(r, "D", "P")]
        parts.insert(r.randint(0, len(parts)), [*teacher(r), (middle, ""), *why])
        return [*join(r, parts), (ask, "")]
    if kind < 0.75:  # A 대신 B
        parts = where(r, "D", "PPGS"[r.randint(0, 1) :])
        old = [
            *teacher(r),
            (
                say(
                    r, " 대신 | 대신에 | 대신 | -> |→| 수업을 | 수업 | 빠지고 |에서 | → | > | 말고 "
                ),
                "",
            ),
        ]
        new = [
            *teacher(r, "NEW"),
            (
                say(
                    r,
                    "이 들어가|이 들어갑니다|| 보강|으로 변경|께서 수업| 투입|으로|이 해주신대|이 맡아|으로 바꿔줘|로 교체|이 들어가요|한테 맡겨줘",
                ),
                "",
            ),
        ]
        if r.random() < 0.2:
            old = [*reason(r), (pick(r, "으로 ", " 때문에 ", " "), ""), *old]
        return [*join(r, [*parts, old + new]), (tail(r), "")]
    if kind < 0.9:  # B가 보강
        parts = where(r, "DP", "GS")
        if r.random() < 0.3:  # 보강은 B
            word = say(r, "보강 |보강은 |보강: |대강 |보강교사 |보강 담당 ")
            end = say(r, "||입니다|이에요|으로 해줘|으로 등록|께 부탁")
            return [*join(r, [*parts, [(word, ""), *teacher(r, "NEW")]]), (end, "")]
        if r.random() < 0.4:  # B가 어느 반 보강
            who = [*teacher(r, "NEW"), (pick(r, "이 ", "께서 ", "가 ", " "), "")]
            target = [(group(r), "GROUP"), (pick(r, " ", "에 ", " 수업 "), "")]
            verb = say(
                r,
                "보강 들어가요|보강 들어가십니다|보강 들어가기로 했어요|대신 들어가요|보강해 주세요|보강 맡아 주신대요|보강",
            )
            return [*join(r, where(r, "DP")), (" ", ""), *who, *target, (verb, "")]
        new = [
            *teacher(r, "NEW"),
            (
                say(
                    r,
                    " 보강|이 보강| 보강으로|께서 보강 들어가| 대강|이 대신 들어가| 선생님이 대신 수업",
                ),
                "",
            ),
        ]
        parts.insert(r.randint(0, len(parts)), new)
        if parts[-1] is not new and r.random() < 0.5:
            parts.append(new) if new not in parts else None
        return [*join(r, parts), (tail(r), "")]
    parts = where(r, "DP", "GS")
    return [
        *join(r, parts),
        (
            say(
                r,
                " 보강 필요| 보강 잡아줘| 보강 선생님 찾아줘| 누가 들어갈 수 있어| 대신 들어갈 선생님| 보강 배정|에 들어가실 분 계신가요? 보강이요|에 들어가 주실 분 있나요| 보강해 주실 분| 보강 구해요",
            ),
            "",
        ),
        (tail(r), ""),
    ]


def cancel(r: random.Random) -> list[Piece]:
    parts = where(r, "D", "PPGTS"[r.randint(0, 1) :])
    if len(parts) < 2:
        parts += where(r, r.choice("PGT"))
    why = []
    if r.random() < 0.3:
        why = [*reason(r), (say(r, "으로| 때문에|이라|이라서"), ""), (" ", "")]
    word = say(
        r,
        "휴강|휴강|휴강|수업 없음|수업 취소|수업 없애줘|수업 안 해|취소|수업 빼줘|휴강 처리|빼 주세요|빼주세요|빼줘|없애 주세요|안 하기로 했어요|수업 없어요|수업 안 합니다|쉬어|비워줘",
    )
    every = say(r, "수업 전부 |수업 모두 |수업 다 |전부 |수업은 ") if r.random() < 0.15 else ""
    return [*join(r, parts), (" ", ""), *why, (every + word + tail(r), "")]


def change_room(r: random.Random) -> list[Piece]:
    parts = where(r, "D", "PPGGST"[r.randint(0, 2) :])
    if len(parts) < 2:
        parts += where(r, "P")
    verb = say(
        r,
        "로 변경|로 교실 변경|로 바꿔줘|에서 해|에서 수업|로 옮겨줘|에서 합니다|로 이동|로 교실 바꿔|에서 진행| 사용|로 장소 변경|으로 교실 이동|에서 할게요|로 옮깁니다",
    )
    move = [(room(r), "ROOM"), (verb, "")]
    if r.random() < 0.2:
        move = [(say(r, "교실을 |교실 |장소를 |장소 "), ""), *move]
    if r.random() < 0.1:
        move = [(pick(r, "교실 말고 ", "교실에서 "), ""), *move]
    elif r.random() < 0.1:
        move = [(room(r), "ROOM"), (pick(r, " 말고 ", "에서 ", " 대신 "), ""), *move]
    return [*join(r, [*parts, move]), (tail(r), "")]


def swap(r: random.Random) -> list[Piece]:
    link = say(r, "랑 |하고 |와 |이랑 | <-> | ↔ | |을 |를 |, |과 |수업이랑 | 수업을 ")
    a: list[Piece] = [(date(r), "DATE"), (" ", ""), (period(r, True), "PERIOD")]
    b: list[Piece] = [(period(r, True), "PERIOD")]
    if r.random() < 0.7:
        b = [(date(r), "DATE"), (" ", ""), *b]
    if r.random() < 0.35:
        a += [(" ", ""), (subject(r), "SUBJECT")]
    if r.random() < 0.3:
        b += [(" ", ""), (subject(r), "SUBJECT")]
    core = [*a, (link, ""), *b]
    g: list[Piece] = [(group(r), "GROUP")]
    where_g = r.random()
    if where_g < 0.55:
        core = [*g, (say(r, " | |은 |반 |, "), ""), *core]
    elif where_g < 0.7:
        core = [*core, (" ", ""), *g]
    elif where_g < 0.8:
        core = [*core[:1], (" ", ""), *g, *core[1:]]
    if r.random() < 0.12:
        core = [*teacher(r), (pick(r, " ", "이 ", " 수업 "), ""), *core]
    verb = say(
        r,
        " 바꿔줘| 맞바꿔줘| 교체| 교체해줘| 서로 바꿔| 수업 교환|로 교체| 바꾸기| 스왑|으로 옮겨줘| 수업 바꿔 주세요| 맞교환|로 이동| 자리 바꿔줘",
    )
    return [*core, (verb, ""), (tail(r), "")]


def event(r: random.Random) -> list[Piece]:
    parts = [[(dates(r), "DATE"), (say(r, "||에|은"), "")]]
    if r.random() < 0.65:
        parts.append([(period(r), "PERIOD"), (say(r, "||에|까지"), "")])
    if r.random() < 0.75:
        parts.append([(group(r, wide=True), "GROUP"), (say(r, "|||은|이| 대상"), "")])
    if r.random() < 0.3:
        r.shuffle(parts)
    name = [
        (r.choice(EVENTS), "REASON"),
        (
            say(
                r,
                "|| 있어요| 있음| 진행| 갑니다|이에요| 행사| 합니다| 때문에 수업 못 해요| 예정| 있습니다| 참여| 출발합니다| 출발| 다녀옵니다| 받아요| 준비|이야| 간대",
            ),
            "",
        ),
    ]
    parts.insert(len(parts) if r.random() < 0.85 else r.randint(0, len(parts)), name)
    return [
        *join(r, parts),
        (say(r, "|| 행사로 등록해줘| 행사 등록| 등록해줘| 넣어줘"), ""),
    ]


OTHER = """안녕하세요|안녕|고마워|감사합니다|이거 어떻게 써?|뭐 할 수 있어|도와줘|점심 메뉴 알려줘|날씨 어때|비밀번호 바꾸고 싶어|로그인이 안 돼요
엑셀 파일 어디에 올려?|학생 명단 보여줘|화면이 안 나와요|처음부터 다시|아니야|응|네|취소|테스트|ㅎㅎ|시간표 인쇄하고 싶어|앱은 언제 나와?|글자 크기 키워줘
오류가 나요|저장이 안 돼|시간표 보여줘|이름이 뭐야|몇 시야|급식 뭐야|방학 언제야|설명서 어디 있어|이 프로그램은 뭐야|누가 만들었어요|양식 파일 주세요|엑셀 양식 받는 곳|버튼이 안 눌려요|화면이 이상해요|담임 선생님 누구예요|선생님 명단 어디서 봐요|교실 목록 보여줘|메뉴가 안 보여요|파일이 안 열려요|인쇄는 어떻게 하나요|다른 사람도 쓸 수 있어?|언제부터 써요|수업 몇 개야|관리자 추가하고 싶어|권한이 없대요""".replace(
    "\n", "|"
).split("|")


def question(r: random.Random) -> list[Piece]:
    """시간표를 물어보는 말. 종류는 other이고 날짜·학급 위치만 쓴다 (app/services/ask.py)."""
    week = say(r, "이번 주|이번주|다음 주|다음주|담주|금주|차주|오늘|내일|모레|월요일|금요일")
    kind = r.random()
    if kind < 0.35:  # 바뀐 것
        when = [(week, "DATE"), (say(r, "||에|에 혹시| 중에"), "")]
        parts = [when] if r.random() < 0.8 else []
        parts += where(r, "", "GG" if r.random() < 0.7 else "T")[:1]
        r.shuffle(parts)
        what = say(
            r,
            "바뀐 수업 있어?|바뀐 거 있어|바뀐 거 뭐야|뭐 바뀌었어?|변경된 수업 알려줘|변경사항 있나요?|시간표 변경 있어?|시간표 바뀌었어|바뀐 시간표 보여줘|휴강 있어?|휴강하는 수업 있나|보강 있어?|수업 바뀐 거 있나요|달라진 수업|교체된 수업 있어?",
        )
        return [*join(r, parts), (" " if parts else "", ""), (what, "")]
    if kind < 0.5:  # 언제인지
        parts = [[(subject(r), "SUBJECT"), (say(r, "||| 수업| 시간|는|은"), "")]]
        if r.random() < 0.5:
            parts.insert(r.randint(0, 1), [(group(r), "GROUP"), (say(r, "||은|는"), "")])
        if r.random() < 0.3:
            parts.insert(0, [(week, "DATE"), (say(r, "||에"), "")])
        when = say(
            r,
            " 언제야?| 언제 있어| 몇 교시야?| 몇교시| 언제예요?| 며칠에 있어| 무슨 요일이야| 언제 해| 몇 교시에 있어?| 들었어?| 있어?",
        )
        return [*join(r, parts), (when, "")]
    if kind < 0.65:  # 교실
        parts = [[(room(r), "ROOM"), (say(r, "||은|는|에서|에|에는"), "")], *where(r, "D", "P")]
        r.shuffle(parts)
        what = say(
            r,
            " 비어 있어?| 비어?| 누가 써| 누가 써요?| 어느 반이 써?| 수업 있어?| 무슨 수업이야| 쓰는 반 있어?| 사용 중이야?",
        )
        return [*join(r, parts), (what, "")]
    parts = where(r, r.choice(("D", "P", "G", "DG", "DP", "PG", "DPG", "DPG", "T", "DT", "DPT")))
    if r.random() < 0.15:
        parts[0] = [(week, "DATE"), (say(r, "||에"), "")] if r.random() < 0.5 else parts[0]
    what = say(
        r,
        " 뭐야?| 뭐야| 뭐예요?| 뭐 있어?| 무슨 수업이야?| 무슨 수업| 무슨 과목이야| 수업 뭐야| 수업 뭐 있어| 시간표 알려줘| 시간표 보여줘| 시간표| 시간표 뭐야| 수업 알려줘| 수업 몇 개야| 수업 있어?| 몇 교시까지 해?| 누구 수업이야| 어디서 해?| 어디서 수업해| 선생님 누구야| 어느 교실이야| 뭐 들었어| 뭐더라|?",
    )
    return [*join(r, parts), (what, "")]


def other(r: random.Random) -> list[Piece]:
    kind = r.random()
    if kind < 0.7:
        return question(r)
    if kind < 0.9:
        return [(r.choice(OTHER) + say(r, "||?|!| 부탁해"), "")]
    if kind < 0.92:  # 아래 줄들의 날짜
        title = say(r, "| 시간표 변경사항| 변경사항| 시간표 변경 안내| 변경 안내|:| 일정| 시간표")
        return [(date(r), "DATE"), (title, "")]
    if kind < 0.95:
        ask = say(r, " 연락처 알려줘| 누구야| 담당 과목이 뭐야| 이메일")
        return [*teacher(r), (ask, "")]
    return [
        *join(r, where(r, r.choice("DG"), "D")),
        (say(r, " 몇 명이야| 담임 누구야| 급식 뭐야| 몇 시에 시작해"), ""),
    ]


MAKERS = dict(zip(INTENTS, (substitute, cancel, change_room, swap, event, other), strict=True))


BEFORE = """저기 |안녕하세요, |그 |혹시 |급해요! |일과 담당입니다. |참고로 |변경: |[변경] |- |죄송한데 |방금 연락받았는데 |갑자기 생긴 일인데 |교무부에서 알려드립니다. |확인해 보니
어제 말씀드린 건데요 |다시 말씀드리면 |지금 전화가 왔는데 |먼저 |하나 더요. |아까 거 말고 |회의에서 정했는데 |교감 선생님 말씀으로는 |수고 많으십니다. |공지합니다. """.replace(
    "\n", " |"
).split("|")
AFTER = """ 확인 부탁드려요| 빨리 좀 봐 주세요| 알려 주시면 감사하겠습니다| 수고하세요| 늦게 말해서 죄송해요| 오늘 안으로 해 주세요| 학생들한테도 알려야 해요| 다른 분들께도 전달해 주세요
 어제 정해졌어요| 바로 반영해 주세요| 이미 허락받았어요| 급한 일이에요| 잊지 말아 주세요| 나머지는 그대로예요| 감사합니다| 맞는지 봐 주세요""".replace(
    "\n", "|"
).split("|")


def without_date(pieces: list[Piece]) -> list[Piece]:
    """날짜를 위 줄에 한 번만 적고 아래에 '1-3 2교시랑 5교시 교체'처럼 쓰는 글"""
    out: list[Piece] = []
    for i, (text, tag) in enumerate(pieces):
        after_date = i and pieces[i - 1][1] == "DATE" and not tag
        if tag != "DATE" and not (after_date and text in (" ", "에", "은", "날", "까지")):
            out.append((text if out else text.lstrip(" ,/"), tag))
    return [p for p in out if p[0]]


def example(r: random.Random) -> tuple[str, list[str], str]:
    """(문장, 글자마다의 꼬리표, 종류)"""
    intent = r.choices(INTENTS, (30, 17, 15, 18, 15, 22))[0]
    pieces = [p for p in MAKERS[intent](r) if p[0]]
    if intent != "other" and r.random() < 0.2:
        pieces = without_date(pieces)
    # 앞뒤에 붙는 말. 이름이 아닌 보통 말도 많이 보여 준다
    if r.random() < 0.25:
        pieces.insert(0, (r.choice(BEFORE), ""))
    if r.random() < 0.2:
        pieces.append((r.choice(AFTER), ""))
    squeeze = r.random() < 0.08  # 띄어쓰기를 안 하는 사람
    chars, tags = [], []
    for text, tag in pieces:
        for i, ch in enumerate(text):
            if squeeze and ch == " ":
                continue
            chars.append(ch)
            tags.append(f"{'B' if i == 0 else 'I'}-{tag}" if tag else "O")
    return "".join(chars), tags, intent
