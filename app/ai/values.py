"""모델이 찾아낸 글자를 실제 값(날짜·교시·학급)으로 바꾼다. DB를 만지지 않는 순수 함수만 둔다."""

import datetime as dt
import re
from dataclasses import dataclass

WEEKDAYS = "월화수목금토일"
_EN_DAYS = ("mon", "tue", "wed", "thu", "fri")
_RELATIVE = (  # 긴 말부터 본다 (내일모레 > 내일)
    ("내일모레", 2),
    ("낼모레", 2),
    ("오늘", 0),
    ("금일", 0),
    ("내일", 1),
    ("명일", 1),
    ("낼", 1),
    ("모레", 2),
    ("글피", 3),
    ("그저께", -2),
    ("그제", -2),
    ("어제", -1),
)
_WEEKS = (
    ("다다음주", 2),
    ("다음주", 1),
    ("담주", 1),
    ("차주", 1),
    ("이번주", 0),
    ("금주", 0),
    ("지난주", -1),
    ("저번주", -1),
)
_RANGE = re.compile(r"부터|~|∼|–|에서")
MAX_RANGE_DAYS = 14


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _date(year: int, month: int, day: int) -> dt.date | None:
    try:
        return dt.date(year, month, day)
    except ValueError:
        return None


def _month_day(month: int, day: int, today: dt.date) -> dt.date | None:
    """연도를 안 쓰면 한 학기(넉 달) 안에 지난 날은 지난 날로, 아니면 처음 오는 날로 본다."""
    for year in (today.year - 1, today.year, today.year + 1):
        found = _date(year, month, day)
        if found and found >= today - dt.timedelta(days=120):
            return found
    return None


def _day_only(day: int, today: dt.date) -> dt.date | None:
    """'28일'은 오늘부터 처음 오는 28일"""
    year, month = today.year, today.month
    for _ in range(12):
        found = _date(year, month, day)
        if found and found >= today:
            return found
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return None


def _one_date(text: str, today: dt.date) -> dt.date | None:
    if m := re.search(r"(\d{4})[-./년](\d{1,2})[-./월](\d{1,2})", text):
        return _date(int(m[1]), int(m[2]), int(m[3]))
    if m := re.search(r"(\d{1,2})(?:월|[-./])(\d{1,2})", text):
        return _month_day(int(m[1]), int(m[2]), today)
    if m := re.search(r"(\d{1,2})일?(?!\d)", text):
        return _day_only(int(m[1]), today)
    for word, days in _RELATIVE:
        if word in text:
            return today + dt.timedelta(days=days)
    week = next((n for word, n in _WEEKS if word in text), None)
    rest = text
    for word, _ in _WEEKS:
        rest = rest.replace(word, "")
    if m := re.search(rf"([{WEEKDAYS}])(?:요일|욜|$)", rest):
        monday = today - dt.timedelta(days=today.weekday())
        found = monday + dt.timedelta(days=WEEKDAYS.index(m[1]) + 7 * (week or 0))
        # 주를 안 말하면 앞으로 처음 오는 그 요일
        return found + dt.timedelta(days=7) if week is None and found < today else found
    return None


def week_word(text: str) -> str | None:
    """'다음 주 월요일' → '다음주'"""
    text = _squash(text)
    return next((word for word, _ in _WEEKS if word in text), None)


def parse_dates(text: str, today: dt.date) -> list[dt.date]:
    """'12/28', '다음 주 화요일', '28~30일' → 날짜들. 못 읽으면 빈 목록."""
    text = _squash(text)
    parts = [p for p in _RANGE.split(text) if p]
    if len(parts) == 2:
        start, end = _one_date(parts[0], today), None
        if start:
            if m := re.fullmatch(r"(\d{1,2})일?(?:까지)?", parts[1]):
                end = _date(start.year, start.month, int(m[1]))
            else:
                end = _one_date(parts[1], start)
        if not start or not end or not 0 <= (end - start).days < MAX_RANGE_DAYS:
            return []
        return [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    found = _one_date(text, today)
    return [found] if found else []


def parse_periods(text: str, max_period: int = 7) -> list[int]:
    """'3교시', '2,3교시', '5교시부터 7교시', '오후', '종일' → 교시들. 못 읽으면 빈 목록."""
    text = re.sub(r"\.0$", "", _squash(text))
    if "오전" in text:
        return list(range(1, min(4, max_period) + 1))
    if "오후" in text:
        return list(range(5, max_period + 1))
    if "종일" in text or "전교시" in text or "모든교시" in text:
        return list(range(1, max_period + 1))
    if m := re.search(r"(\d)(?:교시?)?(?:~|∼|–|-|부터|에서)(\d)", text):
        numbers = list(range(int(m[1]), int(m[2]) + 1))
    else:
        # '56교시'는 5·6교시, '10교시'는 10
        numbers = [
            n
            for word in re.findall(r"\d+", text)
            for n in ([int(word)] if word in ("10", "11", "12") else [int(d) for d in word])
        ]
    return (
        sorted(set(numbers)) if numbers and 1 <= min(numbers) <= max(numbers) <= max_period else []
    )


@dataclass(frozen=True)
class GroupRef:
    """grade가 비면 전교, number가 비면 학년 전체"""

    grade: int | None = None
    number: int | None = None


def parse_groups(text: str) -> list[GroupRef]:
    """'1학년 2반', '1-2', '102', '2학년', '전교생' → 학급들. 못 읽으면 빈 목록."""
    squashed = _squash(text)
    pairs = re.findall(
        r"(?<!\d)([1-3])(?:학년|[-의/])(\d{1,2})(?!\d)|(?<!\d)([1-3])(\d{2})(?!\d)", squashed
    )
    if pairs:
        return list(dict.fromkeys(GroupRef(int(a or c), int(b or d)) for a, b, c, d in pairs))
    if m := re.search(r"([1-3])학년", squashed):
        return [GroupRef(int(m[1]))]
    if re.search(r"전교|전체|전학년|모든|전반", squashed):
        return [GroupRef()]
    return []


def parse_weekday(text: str) -> str | None:
    """엑셀의 '월', '화요일', 'WED' → 월화수목금 중 하나"""
    text = _squash(text).strip("()[]").lower()
    if text[:1] in WEEKDAYS[:5] and text[:1]:
        return text[0]
    return next((WEEKDAYS[i] for i, en in enumerate(_EN_DAYS) if text.startswith(en)), None)


def key(text: str) -> str:
    """이름 비교용: 띄어쓰기·기호·대소문자를 무시한다"""
    text = text.replace("Ⅰ", "1").replace("Ⅱ", "2").replace("Ⅲ", "3")
    return re.sub(r"[\s·.,_()\-]", "", text).lower()


def parse_week(text: str, today: dt.date) -> list[dt.date]:
    """요일 없이 '이번 주', '다음 주'만 말했을 때 그 주 월~금. 아니면 빈 목록."""
    text = re.sub(r"(?:에는|에|은|는|동안|내내)$", "", _squash(text))
    week = next((n for word, n in _WEEKS if word == text), None)
    if week is None:
        return []
    monday = today + dt.timedelta(days=7 * week - today.weekday())
    return [monday + dt.timedelta(days=i) for i in range(5)]
