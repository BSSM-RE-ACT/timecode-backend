"""모델이 읽은 결과를 규칙으로 확정한다.

모델은 가끔 틀리므로, 정해진 모양이 있는 것(날짜·교시·학급)과 DB에 있는 이름(과목·교실·교사)은
글자가 맞는지로 정하고 모델 결과보다 앞세운다. 모델은 규칙으로 정할 수 없는 것에만 쓴다.
그래도 못 읽은 말은 넘겨짚지 않고 알린다. 초안은 사람이 확인하므로 숫자와 때만(leftovers),
질문은 답이 바로 나가므로 뜻을 아는 말이 아니면 전부(unread) 알려서 되묻게 한다.
"""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from app.ai.model import Parsed, Span

_WEEK = r"(?:다다음\s*주|다음\s*주|이번\s*주|지난\s*주|저번\s*주|담주|차주|금주)(?!말)"
_DAY = r"[월화수목금토일](?:요일|욜)"
_PAREN = r"(?:\s*\([월화수목금토일](?:요일)?\)|\s+[월화수목금토일]요일)?"
_ONE_DATE = (
    r"(?:"
    rf"\d{{4}}\s*[-./년]\s*\d{{1,2}}\s*[-./월]\s*\d{{1,2}}(?:일|\.)?{_PAREN}"
    rf"|\d{{1,2}}\s*월\s*\d{{1,2}}\s*일{_PAREN}"
    rf"|(?<![\d/])\d{{1,2}}/\d{{1,2}}(?![\d/]){_PAREN}"
    rf"|(?<![\d.])\d{{1,2}}\.\s?\d{{1,2}}(?:\.(?!\d)|(?=\s|\(|$)){_PAREN}"
    rf"|(?<!\d)\d{{1,2}}일(?!\s*(?:차|간|동안|뒤|후|전)){_PAREN}"
    r"|내일\s*모레|(?<![가-힣])(?:오늘|금일|내일|명일|낼모레|낼|모레|글피|어제|그저께|그제)"
    rf"|{_WEEK}\s*(?:{_DAY}|[월화수목금](?![가-힣]))"
    rf"|(?<![가-힣]){_DAY}"
    r"|(?<![가-힣])[월화수목금](?=\s*\d\s*교시)"
    r")"
)
_TO = r"\s*(?:부터|에서|~|∼|–|-)\s*"
DATE = re.compile(
    rf"{_ONE_DATE}{_TO}(?:{_ONE_DATE}|\d{{1,2}}일?(?!\d|\s*교시))(?:까지)?"
    rf"|(?<!\d)\d{{1,2}}\s*[~∼]\s*\d{{1,2}}일"
    rf"|{_ONE_DATE}|{_WEEK}"
)
PERIOD = re.compile(
    r"(?<!\d)\d(?:\s*교시?)?\s*(?:~|∼|–|-|부터|에서)\s*\d\s*교(?:시|(?![가-힣]))(?:까지)?"
    r"|(?<!\d)\d(?:\s*(?:교시)?\s*[,·/]\s*\d)+\s*교시"
    r"|(?<!\d)\d{1,2}\s*교시|(?<!\d)\d교(?![가-힣])"
    r"|(?<![가-힣])(?:하루\s*종일|종일|전\s*교시|모든\s*교시|오전|오후)"
)
GROUP = re.compile(
    r"(?<!\d)[1-3]\s*학년\s*\d{1,2}\s*반(?:\s*[,·]\s*[1-3]\s*학년\s*\d{1,2}\s*반)*"
    r"|(?<![\d/.-])[1-3]\s*(?:-|의)\s*\d{1,2}(?![\d/.-]|\s*(?:교시|교실|일|호))(?:\s*반)?"
    r"|(?<!\d)[1-3]\d{2}(?!\d|\s*(?:호|교시|번))"
    r"|(?<!\d)[1-3]\s*학년(?:\s*전체|\s*전\s*반)?(?!\s*\d)"
    r"|(?<![가-힣])(?:전교생|전교(?!시)|전체\s*학년|전\s*학년|모든\s*반|전체\s*반)"
)
# 이름 뒤에 붙어도 되는 말. 다른 글자가 이어지면 더 긴 낱말(진로 → 진로특강)이라 이름이 아니다
_AFTER = (
    r"(?=$|[^가-힣A-Za-z0-9]|님|은|는|이|가|을|를|에|의|도|만|랑|과|와|하고|로|으로|께|한테"
    r"|수업|시간|선생|쌤|샘|교사|언제|몇|뭐|무슨|휴강|보강|교체|변경|있|없|말고|대신|비)"
)
_END = re.compile(_AFTER)
# 읽을 수 있는 날짜가 아닌데 때를 말한 것. 그냥 두면 '오늘'로 답하게 된다
_TIME = re.compile(
    r"\d+\s*(?:일|주일?|달|개월)\s*(?:뒤|후|전|동안)|(?:다음|이번|저번|지난|다다음)\s*(?:달|학기|시간|교시|수업|학년)"
    r"|주말|평일|매일|매주|지금|현재|작년|내년|올해|[첫끝]\s*교시|첫\s*수업|마지막|방과\s*후|야자"
    r"|아침|점심|저녁|월초|월말|주초|(?:하루|이틀|사흘|나흘|일주일)\s*(?:뒤|후|전)?"
)
# 질문에서 빼고 읽어도 답이 달라지지 않는 말. 여기 없는 말이 남으면 되묻는다.
# '말고', '빼고', '이후', '까지', '마다'처럼 답이 달라지는 말은 넣지 않는다
_PARTICLE = (
    r"(?:에서는|에서|에는|에도|에|이랑|랑|하고|이고|고|과|와|은|는|이|가|을|를|의|도|엔|날|때|반"
    r"|이야|야|이에요|예요|에요|인가요|인가|인지|이지|이죠|이냐|이니|임|께서|님)"
)
_WORD = (
    r"(?:시간표|시간|수업|과목|교시|교실|장소|우리|반|학급|담임|담당|안녕하세요|선생님|선생|쌤|샘|교사"
    r"|변경|변동|사항|내역|휴강|보강|교체|바뀐|바뀌는|바뀌었|바뀌|바꼈|달라진|달라지는|달라졌"
    r"|무슨|무엇|어떤|뭐|뭔|뭘|머|몇|언제|며칠|요일|어디|누가|누구셔|누구|어느|얼마나"
    r"|있|없어|없나|없지|했|하는|하나|하더라|하지|하니|하냐|해|들었|들어온|들어오는|들어가는|들어가|들어"
    r"|듣는|듣나|들어있|비어|비었|쓰는|쓰나|쓰|써|알려|말해|보여|가르쳐|궁금해|궁금|찾아|확인"
    r"|나의|저의|내|제|나|저|좀|혹시|그럼|거|것|건|게|개|어때|계셔|계시|안녕)"
)
_ENDING = (
    r"(?:습니까|습니다|된|을까요|을까|나요|니까|는지|는데|던데|더라|었어|었지|어요|아요|세요|주세요|주실래요"
    r"|줄래|줘요|줘|주라|봐|셔|시|나|니|냐|지|죠|어|음|는|은|던|을|요|이야|야|예요|에요|이에요|였지|였어|였더라"
    r"|인가요|인가|인지|인데|임|이지|들|에서|서|에|이|가|를|의|도|랑|이랑|부탁해|부탁드려요)"
)
_KNOWN = re.compile(rf"(?:\0+{_PARTICLE}{{0,2}}|{_WORD}{_ENDING}{{0,3}})+")
_NEXT = re.compile(
    r"다음\s*(?:에|번에|번)?(?=[\s\0]*언제)"
)  # '영어 다음에 언제'. '영어 다음에 뭐야'는 다른 말이다


@dataclass
class Vocabulary:
    """DB에 있는 이름. 교사는 로그인한 사람에게만 채운다 (app/services/ask.py)."""

    subjects: Iterable[str] = ()
    rooms: Iterable[str] = ()
    teachers: Iterable[str] = ()
    is_group: Callable[[str], bool] = lambda text: True
    _patterns: list[tuple[str, re.Pattern]] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        for label, names in (
            ("ROOM", self.rooms),
            ("SUBJECT", self.subjects),
            ("TEACHER", self.teachers),
        ):
            for name in names:
                letters = re.sub(r"\s+", "", name)
                if len(letters) > 1:
                    body = r"\s*".join(map(re.escape, letters))
                    before = r"(?<![가-힣A-Za-z0-9])"
                    pattern = re.compile(before + body + _AFTER, re.IGNORECASE)
                    self._patterns.append((label, pattern))

    def find(self, text: str) -> list[Span]:
        return [
            Span(label, m[0], *m.span())
            for label, pattern in self._patterns
            for m in pattern.finditer(text)
        ]


def _overlap(a: Span, b: Span) -> bool:
    return a.start < b.end and b.start < a.end


def _longest(spans: Iterable[Span]) -> list[Span]:
    """겹치면 긴 것만"""
    kept: list[Span] = []
    for span in sorted(spans, key=lambda s: s.start - s.end):
        if not any(_overlap(span, k) for k in kept):
            kept.append(span)
    return kept


def confirm(parsed: Parsed, words: Vocabulary, *, strict: bool = False) -> Parsed:
    """strict면 규칙이나 DB 이름으로 확인되지 않은 모델 결과는 이름일 수 있는 것만 남긴다."""
    text = parsed.text
    names = _longest(words.find(text))
    fixed: list[Span] = []

    def take(label: str, pattern: re.Pattern, ok: Callable[[str], bool] = lambda t: True) -> None:
        for m in pattern.finditer(text):
            span = Span(label, m[0].rstrip(), m.start(), m.start() + len(m[0].rstrip()))
            if ok(span.text) and not any(_overlap(span, f) for f in fixed):
                fixed.append(span)

    # '1-2교실', '과학실 1' 같은 이름 안의 숫자는 학급이나 교시가 아니다
    rooms = [n for n in names if n.label == "ROOM"]
    fixed += rooms
    take("PERIOD", PERIOD)
    take("GROUP", GROUP, words.is_group)
    take("DATE", DATE)

    for name in names:
        if name.label == "ROOM" or any(_overlap(name, f) for f in fixed):
            continue
        guess = next((s for s in parsed.spans if _overlap(s, name)), None)
        if guess and guess.label == "REASON" and guess.end - guess.start > name.end - name.start:
            continue  # '정보 올림피아드 인솔'의 정보
        if name.label == "TEACHER" and guess and guess.label == "NEW":
            name = replace(name, label="NEW")
        fixed.append(name)
    left = [s for s in parsed.spans if not any(_overlap(s, f) for f in fixed)]
    if strict:
        names_only = ("SUBJECT", "ROOM", "TEACHER", "NEW")
        left = [s for s in left if s.label in names_only and _is_word(text, s)]
    spans = sorted([*fixed, *left], key=lambda s: s.start)
    return replace(parsed, spans=tuple(_who_covers(text, spans)))


def _who_covers(text: str, spans: list[Span]) -> list[Span]:
    """'A 선생님 대신 B 선생님', 'A → B': 앞이 원래 교사, 뒤가 대신할 교사"""
    people = [i for i, s in enumerate(spans) if s.label in ("TEACHER", "NEW")]
    if len(people) == 2:
        a, b = people
        between = text[spans[a].end : spans[b].start]
        if re.search(r"대신|→|->|말고", between):
            spans[a] = replace(spans[a], label="TEACHER")
            spans[b] = replace(spans[b], label="NEW")
    return spans


def _is_word(text: str, span: Span) -> bool:
    """이름일 수 있는가. '들어온'의 '온'이나 '크리스마스'의 '크리스'처럼 낱말 일부면 아니다."""
    if re.search(r"[가-힣A-Za-z0-9]$", text[: span.start]) or _TIME.search(span.text):
        return False
    return bool(_END.match(text, span.end)) and not _KNOWN.fullmatch(span.text)


def _rest(parsed: Parsed) -> str:
    left = list(parsed.text)
    for span in parsed.spans:
        left[span.start : span.end] = "\0" * (span.end - span.start)
    return "".join(left)


def leftovers(parsed: Parsed) -> list[str]:
    """어디에도 안 들어간 숫자와 때를 나타내는 말"""
    rest = _rest(parsed)
    found = [m[0].strip() for m in _TIME.finditer(rest)]
    rest = _TIME.sub(" ", rest)
    return found + [m[0].strip() for m in re.finditer(r"\d+[가-힣]?", rest)]


def unread(parsed: Parsed) -> list[str]:
    """뜻을 모르고 지나친 말 전부 (띄어쓰기 단위). 하나라도 있으면 답이 틀릴 수 있다."""
    # 길이를 그대로 두어 원래 문장에서 자리를 찾는다
    rest = _NEXT.sub(lambda m: " " * len(m[0]), _rest(parsed))
    times = [m.span() for m in _TIME.finditer(rest)]
    rest = _TIME.sub(lambda m: " " * len(m[0]), rest)
    words = [
        m.span()
        for m in re.finditer(r"[\0가-힣A-Za-z0-9]+", rest)
        if m[0].strip("\0") and not _KNOWN.fullmatch(m[0])
    ]
    found = [m for m in re.finditer(r"\S+", parsed.text)]
    marks = sorted(times + words)
    return [
        m[0].strip("?!.,~") for m in found if any(a < m.end() and m.start() < b for a, b in marks)
    ]
