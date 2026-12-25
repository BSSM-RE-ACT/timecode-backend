"""모델이 틀리게 읽어도 규칙과 DB 이름으로 바로잡고, 못 읽은 말은 알리는지"""

import pytest

from app.ai.exact import Vocabulary, confirm, leftovers, unread
from app.ai.model import Parsed, Span

WORDS = Vocabulary(
    subjects=["수학", "진로", "정보", "통합과학"],
    rooms=["1-2교실", "실습실1", "음악실"],
    teachers=["김민준", "이서연"],
    is_group=lambda text: "9" not in text,
)


def read(text: str, *guesses: tuple[str, str], strict: bool = False) -> Parsed:
    """guesses는 모델이 짚은 (종류, 말)"""
    spans = [
        Span(label, word, text.index(word), text.index(word) + len(word)) for label, word in guesses
    ]
    return confirm(Parsed(text, tuple(spans), "other", 0.9), WORDS, strict=strict)


def spans(parsed: Parsed) -> list[tuple[str, str]]:
    return [(s.label, s.text) for s in parsed.spans]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1-2 내일 3교시", [("GROUP", "1-2"), ("DATE", "내일"), ("PERIOD", "3교시")]),
        ("12/28(월) 2,3교시", [("DATE", "12/28(월)"), ("PERIOD", "2,3교시")]),
        ("1학년 2반 수학", [("GROUP", "1학년 2반"), ("SUBJECT", "수학")]),
        ("수요일 1-2교시", [("DATE", "수요일"), ("PERIOD", "1-2교시")]),
        ("수요일 1-2 교환", [("DATE", "수요일"), ("GROUP", "1-2")]),
        ("1-2교실 내일", [("ROOM", "1-2교실"), ("DATE", "내일")]),
        ("실습실 1 다음 주 화요일", [("ROOM", "실습실 1"), ("DATE", "다음 주 화요일")]),
        ("28일부터 30일까지 수학", [("DATE", "28일부터 30일까지"), ("SUBJECT", "수학")]),
        ("5교시부터 7교시 103", [("PERIOD", "5교시부터 7교시"), ("GROUP", "103")]),
        ("이번 주 김민준 선생님", [("DATE", "이번 주"), ("TEACHER", "김민준")]),
    ],
)  # fmt: skip
def test_rules_do_not_need_the_model(text: str, expected: list[tuple[str, str]]) -> None:
    assert spans(read(text)) == expected


def test_rules_beat_a_wrong_guess() -> None:
    wrong = read("1-3 2교시랑 5교시 교체", ("DATE", "1"), ("SUBJECT", "3 2교시"))
    assert spans(wrong) == [("GROUP", "1-3"), ("PERIOD", "2교시"), ("PERIOD", "5교시")]


def test_longer_word_is_not_the_name() -> None:
    assert spans(read("내일 진로특강")) == [("DATE", "내일")]
    # 사유 안의 과목 이름은 과목이 아니다
    reason = ("REASON", "정보 올림피아드 인솔")
    assert spans(read("내일 정보 올림피아드 인솔", reason)) == [("DATE", "내일"), reason]


def test_who_covers_whom() -> None:
    both = read("김민준 선생님 대신 이서연 선생님", ("NEW", "김민준"), ("TEACHER", "이서연"))
    assert spans(both) == [("TEACHER", "김민준"), ("NEW", "이서연")]


def test_strict_drops_unchecked_guesses() -> None:
    text = "들어온 삼교시 과학 수업"
    guesses = [("SUBJECT", "온"), ("PERIOD", "삼교시"), ("SUBJECT", "과학")]
    # '과학'은 이름의 일부일 수 있어서 남기고 DB에서 찾게 한다
    parsed = read(text, *guesses, strict=True)
    assert spans(parsed) == [("SUBJECT", "과학")]
    assert unread(parsed) == ["삼교시"]


@pytest.mark.parametrize(
    "text",
    [
        "1-2 내일 3교시 뭐야?",
        "안녕하세요 1-2 내일 시간표 좀 알려주세요",
        "이번 주 바뀐 수업 있어?",
        "우리 반 수학 다음에 언제 있어요?",
        "음악실 모레 3교시에 누가 쓰나요",
    ],
)
def test_everything_read(text: str) -> None:
    assert unread(read(text, strict=True)) == []


@pytest.mark.parametrize(
    ("text", "missed"),
    [
        ("내일 말고 모레 수업", ["말고"]),
        ("내일 5교시 이후 수업", ["이후"]),
        ("내일 5교시까지 뭐야", ["5교시까지"]),
        ("화요일마다 수학 있어?", ["화요일마다"]),
        ("수학 다음에 뭐야", ["다음에"]),
        ("3일 뒤 시간표", ["3일", "뒤"]),
        ("다음 달 시간표", ["다음", "달"]),
        ("이번 주말 수업", ["이번", "주말"]),
        ("지금 무슨 수업이야", ["지금"]),
        ("1-9 내일 시간표", ["1-9"]),
        ("3반 내일 1교시", ["3반"]),
        ("내일 1 3교시", ["1"]),
        ("내일 수업 없는 반", ["없는"]),
        ("내일 플밍 몇 교시", ["플밍"]),
    ],
)
def test_words_that_change_the_answer(text: str, missed: list[str]) -> None:
    assert unread(read(text, strict=True)) == missed


def test_leftovers_in_a_draft() -> None:
    assert leftovers(read("내일 3교시 휴강 부탁드려요")) == []
    assert leftovers(read("이틀 뒤 3교시 4 휴강")) == ["이틀 뒤", "4"]
