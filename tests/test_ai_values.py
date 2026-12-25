"""모델이 찾은 글자를 날짜·교시·학급으로 읽기."""

import datetime as dt

import pytest

from app.ai.labels import CELL_TAGS, INTENTS, SENTENCE_TAGS
from app.ai.model import SIZES, WEIGHTS, clean, encode, spans_of
from app.ai.values import GroupRef, key, parse_dates, parse_groups, parse_periods, parse_weekday
from ml.evaluate import read, score

FRI = dt.date(2026, 12, 25)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("오늘", "2026-12-25"),
        ("낼", "2026-12-26"),
        ("내일모레", "2026-12-27"),
        ("월요일", "2026-12-28"),
        ("금요일", "2026-12-25"),
        ("이번 주 수요일", "2026-12-23"),
        ("다음 주 화요일", "2026-12-29"),
        ("담주 월욜", "2026-12-28"),
        ("다다음주 월", "2027-01-04"),
        ("12/28", "2026-12-28"),
        ("12월 28일(월)", "2026-12-28"),
        ("1/5", "2027-01-05"),
        ("11/18", "2026-11-18"),
        ("9/1", "2026-09-01"),
        ("8/26", "2026-08-26"),
        ("3/2", "2027-03-02"),
        ("28일", "2026-12-28"),
        ("4일", "2027-01-04"),
        ("2027-03-02", "2027-03-02"),
        ("2027년 3월 2일", "2027-03-02"),
    ],
)
def test_one_date(text: str, expected: str) -> None:
    assert parse_dates(text, FRI) == [dt.date.fromisoformat(expected)]


@pytest.mark.parametrize(
    ("text", "first", "last"),
    [
        ("12/28~12/30", 28, 30),
        ("12월 28일부터 30일", 28, 30),
        ("28~30일", 28, 30),
        ("월요일부터 수요일", 28, 30),
    ],
)
def test_date_range(text: str, first: int, last: int) -> None:
    days = parse_dates(text, FRI)
    assert (days[0].day, days[-1].day, len(days)) == (first, last, last - first + 1)


@pytest.mark.parametrize("text", ["2/30", "13/1", "언젠가", "30일~28일", "1/1~12/31"])
def test_bad_date(text: str) -> None:
    assert parse_dates(text, FRI) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3교시", [3]),
        ("2,3교시", [2, 3]),
        ("5교시부터 7교시", [5, 6, 7]),
        ("5~7교시", [5, 6, 7]),
        ("56교시", [5, 6]),
        ("오전", [1, 2, 3, 4]),
        ("오후", [5, 6, 7]),
        ("하루종일", [1, 2, 3, 4, 5, 6, 7]),
        ("3.0", [3]),
        ("10교시", []),
        ("8교시", []),
        ("교시", []),
    ],
)
def test_periods(text: str, expected: list[int]) -> None:
    assert parse_periods(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1학년 2반", [GroupRef(1, 2)]),
        ("1-2", [GroupRef(1, 2)]),
        ("102", [GroupRef(1, 2)]),
        ("1-1, 1-2", [GroupRef(1, 1), GroupRef(1, 2)]),
        ("2학년 전체", [GroupRef(2)]),
        ("전교생", [GroupRef()]),
        ("전 학년", [GroupRef()]),
        ("4-1", []),
    ],
)
def test_groups(text: str, expected: list[GroupRef]) -> None:
    assert parse_groups(text) == expected


def test_weekday_and_key() -> None:
    texts = ["월", "화요일", "(수)", "THU", "Fri", "토", "", "점심"]
    assert [parse_weekday(t) for t in texts] == ["월", "화", "수", "목", "금", None, None, None]
    assert key("수학 Ⅰ") == key("수학1") and key("실습실 2") == key("실습실2")


def test_encode_covers_every_character() -> None:
    ids = encode("각힣 1a※漢")
    assert ids.shape == (7, 3)
    assert ids[0].tolist() == [1, 1, 1]
    assert (ids.max(0) < SIZES).all()
    assert clean("１－２ 수학Ⅰ") == "1-2 수학Ⅰ"


def test_spans() -> None:
    tags = ["B-DATE", "I-DATE", "O", "B-TEACHER", "B-TEACHER", "I-NEW"]
    found = [(s.label, s.text) for s in spans_of("내일 김이박", tags)]
    assert found == [("DATE", "내일"), ("TEACHER", "김"), ("TEACHER", "이"), ("NEW", "박")]


@pytest.mark.parametrize("name", ["sentence_dev", "sentence_test", "cell_dev", "cell_test"])
def test_eval_questions_are_well_formed(name: str) -> None:
    labels = {t[2:] for t in (SENTENCE_TAGS if "sentence" in name else CELL_TAGS) if t != "O"}
    rows = read(name)
    assert len(rows) >= 20
    for text, spans, intent in rows:
        assert "[" not in text and {s[0] for s in spans} <= labels
        assert intent in (INTENTS if "sentence" in name else (None,))


@pytest.mark.parametrize("name", ["sentence_dev", "cell_dev"])
def test_trained_model_score(name: str) -> None:
    """저장된 모델이 덜 학습됐거나 라벨 순서와 안 맞으면 걸린다."""
    if not (WEIGHTS / f"{name.split('_')[0]}.npz").exists():
        pytest.skip("학습된 모델이 아직 없음 (ml/README.md)")
    assert score(name)["모두 맞음"] >= 0.8


def test_date_before_new_year() -> None:
    """1월에 말한 12/28은 지난달이다"""
    assert parse_dates("12/28", dt.date(2027, 1, 5)) == [dt.date(2026, 12, 28)]


def test_date_from_first_day_of_term() -> None:
    """학기 말에도 그 학기 첫 주는 지난 날이다"""
    assert parse_dates("3/2", dt.date(2027, 7, 20)) == [dt.date(2027, 3, 2)]
