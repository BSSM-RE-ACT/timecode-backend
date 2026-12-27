"""AI 도우미: 초안·안내문·엑셀 양식. 모델이 읽은 결과는 손으로 넣어 학습과 상관없이 확인한다."""

import datetime as dt
import re
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai.model import Parsed, Span
from app.models.tables import Change, Group, Teacher
from app.schemas.assistant import AssistantDraft
from app.services import sheet_fit
from app.services.assistant import draft_from, drafts_from, notice, split_text
from app.services.common import InvalidError
from tests.test_conflicts import MON, URL, change, slots  # noqa: F401

BASE = "/api/admin/assistant"
TODAY = MON - dt.timedelta(days=1)


def parse(intent: str, marked: str, confidence: float = 0.9) -> Parsed:
    """'[내일|DATE] 휴강'처럼 답을 적어 둔 문장"""
    text, spans, at = "", [], 0
    for m in re.finditer(r"\[([^|\]]+)\|([A-Z]+)\]", marked):
        text += marked[at : m.start()]
        spans.append(Span(m[2], m[1], len(text), len(text) + len(m[1])))
        text, at = text + m[1], m.end()
    return Parsed(text + marked[at:], tuple(spans), intent, confidence)


def ask(db: Session, intent: str, marked: str, confidence: float = 0.9) -> AssistantDraft:
    return draft_from(db, parse(intent, marked, confidence), TODAY)


@pytest.fixture
def s(slots: SimpleNamespace, db: Session) -> SimpleNamespace:  # noqa: F811
    """월 1교시: 1반 수학(김) / 2반 국어(이). 월 2교시: 1반 수학(김)."""
    slots.g1.code, slots.g1.name = "1-1", "1학년 1반"
    slots.g2.code, slots.g2.name = "1-2", "1학년 2반"
    slots.free = Teacher(name="박여유", subjects=["테스트수학"])
    slots.other = Teacher(name="가여유", subjects=["테스트국어"])
    db.add_all([slots.free, slots.other])
    db.commit()
    return slots


# ---------- 보강 ----------
def test_substitute_covers_every_lesson_of_teacher(db: Session, s: SimpleNamespace) -> None:
    d = ask(db, "substitute", "[내일|DATE] [김선생|TEACHER] 선생님 [출장|REASON]")
    assert d.questions == []
    changes = [c.change for c in d.changes]
    assert [(c.period_number, c.group_id) for c in changes] == [(1, s.g1.id), (2, s.g1.id)]
    assert {(c.teacher_id, c.new_teacher_id, c.memo) for c in changes} == {(s.t1.id, None, "출장")}
    # 1교시에는 이선생이 수업 중이라 빠지고, 같은 과목 교사가 먼저
    first, second = ([t.id for t in c.candidates] for c in d.changes)
    assert s.t2.id not in first and s.t2.id in second
    assert first[0] == s.free.id and s.t1.id not in first + second


def test_substitute_with_new_teacher_can_be_saved(
    client: TestClient, db: Session, s: SimpleNamespace
) -> None:
    d = ask(db, "substitute", "[내일|DATE] [1교시|PERIOD] [1-1|GROUP] [박여유|NEW]쌤 보강")
    body = {"changes": [c.change.model_dump(mode="json") for c in d.changes]}
    res = client.post(f"{URL}/batch", json=body)
    assert res.status_code == 201, res.text
    saved = res.json()["changes"][0]
    assert (saved["teacher_id"], saved["new_teacher_id"]) == (s.t1.id, s.free.id)


def test_teacher_who_does_not_teach_the_lesson_is_the_substitute(
    db: Session, s: SimpleNamespace
) -> None:
    d = ask(db, "substitute", "[내일|DATE] [1교시|PERIOD] [1-1|GROUP] 보강 [박여유|TEACHER]")
    only = d.changes[0].change
    assert (only.teacher_id, only.new_teacher_id) == (s.t1.id, s.free.id)
    d = ask(db, "substitute", "[내일|DATE] [1교시|PERIOD] [1-1|GROUP] [김선생|TEACHER] 출장")
    only = d.changes[0].change
    assert (only.teacher_id, only.new_teacher_id) == (s.t1.id, None)


def test_busy_new_teacher_is_noted(db: Session, s: SimpleNamespace) -> None:
    d = ask(db, "substitute", "[내일|DATE] [1교시|PERIOD] [1-1|GROUP] [이선생|NEW] 보강")
    assert "비어 있지 않아요" in d.notes[0]


def test_unknown_and_ambiguous_teacher(db: Session, s: SimpleNamespace) -> None:
    """명단에 없는 이름은 지어내지 않고, 겹치면 되묻는다."""
    d = ask(db, "substitute", "[내일|DATE] [홍길동|TEACHER] 병가")
    assert d.changes == [] and "찾지 못했어요" in d.questions[0]
    d = ask(db, "substitute", "[내일|DATE] [여유|TEACHER]쌤 병가")
    assert d.changes == [] and "가여유, 박여유" in d.questions[0]
    assert ask(db, "substitute", "[내일|DATE] [김|TEACHER]쌤 병가").questions == []


# ---------- 휴강·행사·교실 ----------
def test_cancel(db: Session, s: SimpleNamespace) -> None:
    d = ask(db, "cancel", "[내일|DATE] [2교시|PERIOD] [1-1|GROUP] 휴강")
    assert [(c.change.period_number, c.change.group_id) for c in d.changes] == [(2, s.g1.id)]
    d = ask(db, "cancel", "[내일|DATE] [김선생|TEACHER] 수업 취소")
    assert len(d.changes) == 2
    assert "어느 학급" in ask(db, "cancel", "[내일|DATE] 휴강").questions[0]


def test_event_scope(db: Session, s: SimpleNamespace) -> None:
    d = ask(db, "event", "[내일|DATE] [체육대회|REASON]")
    only = d.changes[0].change
    assert (only.scope, only.period_number, only.memo) == ("all", None, "체육대회")
    assert "전교" in d.notes[0]
    d = ask(db, "event", "[내일|DATE] [1,2교시|PERIOD] [1학년|GROUP] [견학|REASON]")
    assert len(d.changes) == 2 * db.scalar(
        select(func.count()).select_from(Group).where(Group.grade == 1, Group.type == "class")
    )


def test_absent_teacher_is_not_a_school_event(db: Session, s: SimpleNamespace) -> None:
    """모델이 행사로 잘못 봐도 교사 한 명의 출장으로 전교 수업을 비우지 않는다."""
    d = ask(db, "event", "[김선생|TEACHER] 선생님 [내일|DATE] [1교시|PERIOD] [출장|REASON]", 0.55)
    assert d.intent == "substitute" and d.questions == []
    assert [(c.change.type, c.change.group_id) for c in d.changes] == [("substitute", s.g1.id)]
    d = ask(db, "event", "[내일|DATE] [1교시|PERIOD] [김선생|TEACHER] 선생님 특강")
    assert d.changes == [] and "전교 행사인지" in d.questions[0]


def test_room(db: Session, s: SimpleNamespace) -> None:
    d = ask(db, "room", "[내일|DATE] [1교시|PERIOD] [1-1|GROUP] [테스트 실|ROOM]로")
    assert d.changes[0].change.room_id == s.room.id
    d = ask(db, "room", "[내일|DATE] [1교시|PERIOD] [1-1|GROUP] [없는방|ROOM]로")
    assert d.changes == [] and "없는방" in d.questions[0]


# ---------- 교체 ----------
def test_swap_can_be_saved(client: TestClient, db: Session, s: SimpleNamespace) -> None:
    d = ask(db, "swap", "[1-1|GROUP] [내일|DATE] [2교시|PERIOD]랑 [3교시|PERIOD] 바꿔줘")
    assert d.swap and "(빈 시간)" in d.swap.target_label
    res = client.post(f"{URL}/swap", json=d.swap.swap.model_dump(mode="json"))
    assert res.status_code == 201, res.text


def test_swap_starts_from_the_lesson(db: Session, s: SimpleNamespace) -> None:
    d = ask(db, "swap", "[1-1|GROUP] [내일|DATE] [3교시|PERIOD]랑 [2교시|PERIOD] 바꿔줘")
    assert d.swap and d.swap.swap.source.period_number == 2
    d = ask(db, "swap", "[1-1|GROUP] [내일|DATE] [3교시|PERIOD] 바꿔줘")
    assert d.swap is None and "두 시간" in d.questions[0]


def test_swap_keeps_each_date_with_its_period(db: Session, s: SimpleNamespace) -> None:
    marked = "[1-1|GROUP] [3/16|DATE] [1교시|PERIOD]랑 [3/9|DATE] [3교시|PERIOD] 교체"
    d = ask(db, "swap", marked)
    assert d.swap
    source, target = d.swap.swap.source, d.swap.swap.target
    assert (source.date.day, source.period_number) == (16, 1)
    assert (target.date.day, target.period_number) == (9, 3)


# ---------- 되묻기 ----------
def test_asks_back(db: Session, s: SimpleNamespace) -> None:
    assert "날짜" in ask(db, "cancel", "[1-1|GROUP] 휴강").questions[0]
    assert ask(db, "other", "안녕").questions
    assert ask(db, "cancel", "[내일|DATE] [1-1|GROUP]", confidence=0.3).questions
    # 일요일이라 수업이 없음
    d = ask(db, "cancel", "[오늘|DATE] [김선생|TEACHER] 휴강")
    assert d.changes == [] and "없어요" in d.notes[0]


def test_draft_saves_nothing(db: Session, s: SimpleNamespace) -> None:
    ask(db, "cancel", "[내일|DATE] [1-1|GROUP] 휴강")
    assert db.scalar(select(func.count()).select_from(Change).where(Change.date == MON)) == 0


# ---------- 여러 건 ----------
def test_split_text() -> None:
    text = """안녕하세요. 변경 알려드립니다!
[홍길동] [오후 3:12] 1. 내일 휴강
--------------- 2026년 12월 25일 금요일 ---------------
① 3교시 보강
2) 5교시 휴강
12. 28. 3교시 휴강

- 1-2 휴강"""
    assert split_text(text) == [
        "안녕하세요.",
        "변경 알려드립니다!",
        "내일 휴강",
        "3교시 보강",
        "5교시 휴강",
        "12. 28. 3교시 휴강",
        "1-2 휴강",
    ]


@pytest.mark.parametrize(
    "line",
    ["12/28 1-1 휴강", "6교시 휴강", "6 교시 휴강", "1-3 2교시 휴강", "28일 휴강", "김선생 출장"],
)
def test_list_number_is_removed(line: str) -> None:
    assert split_text(f"2. {line}") == split_text(f"2) {line}") == [line]


@pytest.mark.parametrize("line", ["12. 28. 휴강", "12. 28 휴강", "12. 28(월) 휴강", "12.28 휴강"])
def test_date_is_not_a_list_number(line: str) -> None:
    assert split_text(line) == [line]


def test_drafts_take_the_date_above(db: Session, s: SimpleNamespace) -> None:
    lines = [
        ("other", "수고 많으십니다"),
        ("other", "[내일|DATE] 시간표 변경사항"),
        ("cancel", "[1교시|PERIOD] [1-1|GROUP] 휴강"),
        ("substitute", "[김선생|TEACHER] 선생님 [2교시|PERIOD] [출장|REASON]"),
        ("substitute", "보강 부탁드려요"),
    ]
    read = {p.text: p for p in (parse(*line) for line in lines)}
    result = drafts_from(db, list(read), TODAY, read.__getitem__)
    assert [(i.draft.intent, len(i.draft.changes)) for i in result.items] == [
        ("cancel", 1),
        ("substitute", 1),
    ]
    assert {c.change.date for i in result.items for c in i.draft.changes} == {MON}
    assert "내일" in result.items[0].draft.notes[0]
    assert result.skipped == ["수고 많으십니다", "보강 부탁드려요"]


def test_single_line_is_never_skipped(db: Session, s: SimpleNamespace) -> None:
    result = drafts_from(db, ["안녕"], TODAY, lambda text: Parsed(text, (), "other", 0.9))
    assert result.items[0].draft.questions and not result.skipped


# ---------- 안내문 ----------
def test_notice(client: TestClient, db: Session, s: SimpleNamespace) -> None:
    for body in (
        change("substitute", 1, group_id=s.g1.id, teacher_id=s.t1.id, new_teacher_id=s.free.id)
        | {"memo": "병가"},
        change("cancel", 2, group_id=s.g1.id),
    ):
        assert client.post(URL, json=body).status_code == 201
    text = client.get(f"{BASE}/notice", params={"date": str(MON)}).json()["text"]
    assert "3월 9일(월)" in text
    assert "1교시 1학년 1반: 테스트수학 담당 김○생 → 박○유" in text
    assert "2교시 1학년 1반: 테스트수학 휴강입니다." in text
    # 실명과 사유는 나가지 않는다
    assert "김선생" not in text and "병가" not in text


def test_notice_without_changes(db: Session, s: SimpleNamespace) -> None:
    result = notice(db, MON)
    assert result.count == 0 and "변경된 수업이 없습니다" in result.text


# ---------- 엑셀 ----------
def xlsx(sheets: dict[str, list[list[object]]], merge: str | None = None) -> bytes:
    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        page = book.create_sheet(name)
        for row in rows:
            page.append(row)
        if merge:
            page.merge_cells(merge)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def fake_tagger(text: str) -> Parsed:
    """정해진 낱말만 찾는 가짜 모델"""
    patterns = {
        "DAY": r"^[월화수목금]$",
        "PERIOD": r"^\d교시|^\d$",
        "GROUP": r"\d-\d",
        "SUBJECT": r"테스트(?:수학|국어)|수학",
        "TEACHER": r"[김이박]선생|박여유|박여우",
        "ROOM": r"테스트실",
    }
    spans = [Span(k, m[0], *m.span()) for k, p in patterns.items() for m in re.finditer(p, text)]
    return Parsed(text, tuple(spans))


def rows_of(result) -> list[tuple]:
    return [(r.day, r.period, r.group, r.subject, r.teacher, r.room) for r in result.rows]


def test_grid_sheet(db: Session, s: SimpleNamespace) -> None:
    """요일이 위, 교시가 왼쪽, 학급은 시트 이름. 교사는 칸 안이나 아래 칸에 있다."""
    content = xlsx(
        {
            "1-1": [
                ["2099학년도 시간표"],
                ["", "월", "화"],
                ["1교시", "테스트수학\n김선생", "테스트국어"],
                ["", "", "이선생"],
                ["2교시", "테스트국어(이선생)", None],
            ]
        }
    )
    assert rows_of(sheet_fit.fit(db, content, fake_tagger)) == [
        ("월", 1, "1-1", "테스트수학", "김선생", ""),
        ("월", 2, "1-1", "테스트국어", "이선생", ""),
        ("화", 1, "1-1", "테스트국어", "이선생", ""),
    ]


def test_merged_day_and_group_headers(db: Session, s: SimpleNamespace) -> None:
    """요일 칸이 합쳐져 있고 학급이 옆으로 늘어선 표"""
    content = xlsx(
        {
            "전체": [
                ["요일", "교시", "1-1", "1-2"],
                ["월", 1, "테스트수학", "테스트국어"],
                [None, 2, "테스트국어", None],
            ]
        },
        merge="A2:A3",
    )
    assert rows_of(sheet_fit.fit(db, content, fake_tagger)) == [
        ("월", 1, "1-1", "테스트수학", "", ""),
        ("월", 2, "1-1", "테스트국어", "", ""),
        ("월", 1, "1-2", "테스트국어", "", ""),
    ]


def test_table_sheet_and_unknown_names(db: Session, s: SimpleNamespace) -> None:
    content = xlsx(
        {
            "목록": [
                ["학년", "반", "요일", "교시", "과목", "담당교사", "교실"],
                [1, 1, "월", 1, "테스트수학", "김선생, 이선생", "테스트실"],
                [None, None, None, 2, "테스트 국어", "박여우", None],
                [1, 2, "화", 9, "테스트수학", "김선생", None],
            ]
        }
    )
    result = sheet_fit.fit(db, content, fake_tagger)
    assert rows_of(result) == [
        ("월", 1, "1-1", "테스트수학", "김선생, 이선생", "테스트실"),
        ("월", 2, "1-1", "테스트국어", "박여우", ""),
    ]
    # 비슷한 이름은 알려 주기만 하고 고치지 않는다
    assert [(u.field, u.text) for u in result.unknown] == [("teacher", "박여우")]
    assert "박여유" in result.unknown[0].suggestions
    assert "9교시" in result.notes[0]


def no_model(text: str) -> Parsed:
    raise AssertionError(f"모양이 정해진 표는 모델 없이 읽어야 한다: {text}")


def test_teacher_overview(db: Session, s: SimpleNamespace) -> None:
    """학교 프로그램이 내보낸 교사별 전체표. 함께 가르치는 수업은 한 줄로 합친다."""
    content = xlsx(
        {
            "주간시간표": [
                ["주간시간표"],
                ["교사", "월", None, "화"],
                [None, 1, 2, 1],
                ["김선생(02)", "101_x000D_\n테스트수학", None, "102_x000D_\n테스트수학"],
                ["이선생(01)", "101_x000D_\n테스트수학", "_x000D_\n", None],
            ]
        },
        merge="B2:C2",
    )
    result = sheet_fit.fit(db, content, no_model)
    assert rows_of(result) == [
        ("월", 1, "1-1", "테스트수학", "김선생, 이선생", ""),
        ("화", 1, "1-2", "테스트수학", "김선생", ""),
    ]
    assert result.unknown == [] and result.notes == []


def test_class_overview_with_cut_names(db: Session, s: SimpleNamespace) -> None:
    """학급별 전체표는 이름이 두 글자로 잘려 있다. 한 명뿐이면 채우고, 여럿이면 되묻는다."""
    db.add_all([Teacher(name="최현준"), Teacher(name="최현지")])
    db.commit()
    content = xlsx(
        {
            "전체시간표": [
                ["전체시간표"],
                ["학급", "월", None],
                [None, 1, 2],
                ["1-1", "테스트수학_x000D_\n김선", "테스트국어_x000D_\n최현"],
            ]
        },
        merge="B2:C2",
    )
    result = sheet_fit.fit(db, content, no_model)
    assert rows_of(result) == [
        ("월", 1, "1-1", "테스트수학", "김선생", ""),
        ("월", 2, "1-1", "테스트국어", "최현", ""),
    ]
    assert "김선 → 김선생" in result.notes[0]
    assert [(u.text, u.suggestions[:2]) for u in result.unknown] == [("최현", ["최현준", "최현지"])]


def test_same_lesson_in_two_sheets_is_merged(db: Session, s: SimpleNamespace) -> None:
    content = xlsx(
        {
            "1-1": [["", "월"], [1, "테스트수학"]],
            "김선생": [["", "월"], [1, "1-1 테스트수학"]],
        }
    )
    result = sheet_fit.fit(db, content, fake_tagger)
    assert rows_of(result) == [("월", 1, "1-1", "테스트수학", "김선생", "")]


def test_homeroom_teacher_in_title_is_not_the_lesson_teacher(
    db: Session, s: SimpleNamespace
) -> None:
    content = xlsx({"시간표": [["1-1 담임 이선생"], ["", "월"], [1, "테스트수학"]]})
    assert rows_of(sheet_fit.fit(db, content, fake_tagger))[0][4] == ""


def test_bad_file(db: Session) -> None:
    for content in (b"not a zip", b"0" * (5 * 1024 * 1024 + 1)):
        with pytest.raises(InvalidError):
            sheet_fit.fit(db, content, fake_tagger)


def test_export_passes_import_columns(client: TestClient, s: SimpleNamespace) -> None:
    row = {"day": "월", "period": 1, "group": "1-1", "subject": "=1+1", "teacher": "김선생,이선생"}
    res = client.post(
        f"{BASE}/sheet/export",
        json={"term_code": "2099-1", "effective_from": "2099-03-01", "rows": [row]},
    )
    assert res.status_code == 200, res.text
    page = load_workbook(BytesIO(res.content))["기본시간표"]
    assert [c.value for c in page[1]][:3] == ["학기코드", "적용시작일", "요일"]
    assert [c.value for c in page[2]][5:] == ["=1+1", "김선생, 이선생", None]
    assert page["F2"].data_type == "s"


# ---------- 권한 ----------
def test_admin_only(anon: TestClient) -> None:
    assert anon.post(f"{BASE}/drafts", json={"text": "내일 휴강"}).status_code == 401
    assert anon.get(f"{BASE}/notice", params={"date": str(MON)}).status_code == 401


def test_without_trained_model(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr("app.api.routes.assistant.WEIGHTS", tmp_path)
    res = client.post(f"{BASE}/drafts", json={"text": "내일 휴강"})
    assert res.status_code == 503 and "학습" in res.json()["detail"]
