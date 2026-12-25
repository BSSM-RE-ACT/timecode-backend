"""말로 시간표 물어보기. 모델이 읽은 결과는 손으로 넣어 학습과 상관없이 확인한다."""

import datetime as dt
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.ai.model import Parsed
from app.ai.values import parse_week
from app.schemas.ask import AskAnswer
from app.services.ask import STAFF_ONLY, answer_from
from tests.test_assistant import TODAY, parse, s  # noqa: F401
from tests.test_conflicts import MON, URL, change, slots  # noqa: F401


def ask(db: Session, marked: str, **who) -> AskAnswer:
    return answer_from(db, parse("other", marked), TODAY, **who)


def test_one_lesson(db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    a = ask(db, "[1-1|GROUP] [내일|DATE] [1교시|PERIOD] 뭐야?")
    assert a.answer == "3/9(월) 1교시 1학년 1반: 테스트수학 (김○생 선생님)"
    assert [(x.period_number, x.teachers) for x in a.lessons] == [(1, ["김○생"])]
    assert "김선생" in ask(db, "[1-1|GROUP] [내일|DATE] [1교시|PERIOD]", staff=True).answer


def test_my_class_is_used_only_when_no_class_is_said(
    db: Session,
    s: SimpleNamespace,  # noqa: F811
) -> None:
    assert len(ask(db, "[내일|DATE] 수업 뭐야", my_class="1-1").lessons) == 2
    assert len(ask(db, "[1-2|GROUP] [내일|DATE] 수업 뭐야", my_class="1-1").lessons) == 1
    assert "어느 반" in ask(db, "[내일|DATE] 수업 뭐야").questions[0]


def test_changed_lessons(client: TestClient, db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    q = "[이번 주|DATE] 바뀐 수업 있어?"
    monday = MON + dt.timedelta(days=0)
    assert answer_from(db, parse("other", q), monday, my_class="1-1").answer.endswith("없어요.")
    for body in (
        change("substitute", 1, group_id=s.g1.id, teacher_id=s.t1.id, new_teacher_id=s.free.id),
        change("cancel", 2, group_id=s.g1.id) | {"memo": "병가"},
    ):
        assert client.post(URL, json=body).status_code == 201
    a = answer_from(db, parse("other", q), monday, my_class="1-1")
    assert [(x.status, x.teachers, x.before) for x in a.lessons] == [
        ("changed", ["박○유"], "테스트수학 · 김○생"),
        ("cancelled", ["김○생"], None),
    ]
    assert "병가" not in a.model_dump_json()
    # 날짜를 안 말하면 앞으로 일주일
    assert len(ask(db, "바뀐 거 있어?", my_class="1-1").lessons) == 2
    # 한 칸만 물었는데 휴강이면 휴강이라고 답한다
    one = ask(db, "[1-1|GROUP] [내일|DATE] [2교시|PERIOD] 뭐야")
    assert one.answer == "3/9(월) 2교시 1학년 1반: 테스트수학 휴강이에요."


def test_when_is_the_subject(db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    a = ask(db, "[테스트국어|SUBJECT] 언제야?", my_class="1-2")
    assert [(x.date, x.period_number) for x in a.lessons] == [(MON, 1)]


def test_teacher_names_need_login(db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    q = "[내일|DATE] [{}|TEACHER] 선생님 수업"
    # 명단에 있든 없든 답이 같아야 이름을 알아낼 수 없다
    known, unknown = (ask(db, q.format(name)) for name in ("김선생", "없는이"))
    assert known == unknown and known.questions == [STAFF_ONLY] and not known.lessons
    assert len(ask(db, q.format("김선생"), staff=True).lessons) == 2


def test_asks_back_instead_of_guessing(db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    for text, why in (
        ("1-1 내일 2교시 말고 1교시", "'말고'"),
        ("1-1 내일 플밍", "'플밍'"),
        ("1-1 3/9(화) 1교시", "요일이 달라요"),
        ("1-1 테스트수학쌤 내일 수업", "누구인지"),
        ("1-9 내일 1교시", "'1-9'"),
    ):
        a = ask(db, text)
        assert a.answer is None and a.lessons == [], text
        assert why in " ".join(a.questions), text
    # 두 사람을 말하면 한 사람만 골라 답하지 않는다
    two = ask(db, "[김선생|TEACHER] [이선생|NEW] 내일 수업", staff=True)
    assert "한 분씩" in " ".join(two.questions)


def test_model_mistakes_are_corrected(db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    a = ask(db, "[1-1 내일|SUBJECT] [1교시|DATE] 뭐야?")
    assert a.answer == "3/9(월) 1교시 1학년 1반: 테스트수학 (김○생 선생님)"


def test_name_is_hidden_even_if_the_model_misses_it(db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    real, fake = (ask(db, f"{name} 선생님 내일 수업") for name in ("김선생", "홍길동"))
    assert real.questions == [STAFF_ONLY] == fake.questions


def test_days_apart_are_listed(db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    # 뒤의 '수요일'도 다음 주다
    a = ask(db, "1-1 다음 주 월요일이랑 수요일 7교시")
    assert a.answer.startswith("3/9(월), 3/11(수) 7교시")


def test_own_lessons_of_teacher(db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    who = {"staff": True, "my_teacher": s.t2.id}
    assert [x.group for x in ask(db, "[내일|DATE] 내 수업", my_class="1-1", **who).lessons] == [
        "1학년 2반"
    ]


def test_not_about_timetable(db: Session, s: SimpleNamespace) -> None:  # noqa: F811
    a = ask(db, "안녕", my_class="1-1")
    assert a.answer is None and a.questions


def test_endpoint(anon: TestClient, s: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr("app.services.ask.sentence_tagger", lambda: lambda text: Parsed(text, ()))
    monkeypatch.setattr("app.api.routes.ask.need_model", lambda name: None)
    res = anon.post("/api/ask", json={"text": "오늘 수업 뭐야", "my_class": "1-1"})
    assert res.status_code == 200, res.text
    assert "수업이 없어요" in res.json()["answer"]
    assert anon.post("/api/ask", json={"text": "가" * 201}).status_code == 422
    assert anon.post("/api/ask", json={"text": "수업", "my_class": "4-1"}).status_code == 422


def test_parse_week() -> None:
    today = dt.date(2026, 12, 25)  # 금
    assert parse_week("이번 주", today)[0] == dt.date(2026, 12, 21)
    assert parse_week("다음주에", today)[-1] == dt.date(2027, 1, 1)
    assert parse_week("다음 주 화요일", today) == parse_week("내일", today) == []
