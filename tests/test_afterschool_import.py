"""엑셀 방과후 시트 업로드."""

from io import BytesIO
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import BaseSlot, ChangeLog, Group, GroupType, SlotGroup, Subject
from app.services import workbook_import
from tests.test_afterschool import periods
from tests.test_workbook_import import workbook

ROW = (
    "2099-1",
    "2099-03-02",
    "2099-06-30",
    "로봇 제작",
    "2",
    "월",
    "방과후1",
    "김선생",
    "테스트실",
)


@pytest.fixture
def school(db: Session, seed: SimpleNamespace) -> SimpleNamespace:
    periods(db, seed.term.id, "기본", range(1, 12))
    return seed


def row(**kw: str) -> tuple[str, ...]:
    names = workbook_import.AFTERSCHOOL_HEADERS
    return tuple(kw.get(name, value) for name, value in zip(names, ROW, strict=True))


def upload(db: Session, *rows: tuple[str, ...], **sheets: list) -> list[tuple[str, str | None]]:
    """미리보기에서 문제가 없으면 저장까지 한다."""
    content = workbook(reference_sheets={**sheets, "방과후": list(rows)})
    issues, revision = workbook_import.preview_upload(db, content, 7, None)
    db.commit()
    if not issues:
        workbook_import.commit_upload(
            db,
            BytesIO(content),
            user_id=db.info["admin"],
            max_period=7,
            term_code=None,
            preview_revision=revision,
        )
    assert all(i.sheet in {"방과후", *sheets} for i in issues)
    return [(i.code, i.cell) for i in issues]


@pytest.fixture(autouse=True)
def admin(db: Session, seed: SimpleNamespace) -> None:
    db.info["admin"] = seed.admin.id
    db.commit()


def saved(db: Session) -> list[tuple]:
    q = (
        select(
            Group.name,
            BaseSlot.weekday,
            BaseSlot.period_number,
            BaseSlot.effective_from,
            BaseSlot.effective_to,
        )
        .join(SlotGroup, SlotGroup.group_id == Group.id)
        .join(BaseSlot, BaseSlot.id == SlotGroup.slot_id)
        .order_by(
            BaseSlot.effective_from,
            Group.name.collate("C"),
            BaseSlot.weekday,
            BaseSlot.period_number,
        )
    )
    return [(n, w, p, str(a), str(b)) for n, w, p, a, b in db.execute(q)]


def test_row_becomes_two_periods(db: Session, school: SimpleNamespace) -> None:
    assert upload(db, ROW, row(요일="수", 시간="방과후2", 교사="", 교실="")) == []
    span = ("2099-03-02", "2099-06-30")
    assert saved(db) == [
        ("로봇 제작", 1, 8, *span),
        ("로봇 제작", 1, 9, *span),
        ("로봇 제작", 3, 10, *span),
        ("로봇 제작", 3, 11, *span),
    ]
    group = db.scalar(select(Group).where(Group.name == "로봇 제작"))
    assert (group.type, group.grade) == (GroupType.afterschool, 2)
    assert db.scalar(select(Subject.id).where(Subject.name == "로봇 제작"))
    batches = set(db.scalars(select(ChangeLog.batch_id)))
    assert len(batches) == 1 and None not in batches


def test_reupload_replaces_only_that_course(db: Session, school: SimpleNamespace) -> None:
    db.commit()
    assert upload(db, ROW, row(강좌명="코딩", 교사="이선생", 교실="")) == []
    db.commit()
    assert upload(db, row(시작일="2099-05-01", 요일="화")) == []
    assert saved(db) == [
        ("로봇 제작", 1, 8, "2099-03-02", "2099-04-30"),
        ("로봇 제작", 1, 9, "2099-03-02", "2099-04-30"),
        ("코딩", 1, 8, "2099-03-02", "2099-06-30"),
        ("코딩", 1, 9, "2099-03-02", "2099-06-30"),
        ("로봇 제작", 2, 8, "2099-05-01", "2099-06-30"),
        ("로봇 제작", 2, 9, "2099-05-01", "2099-06-30"),
    ]
    # 끝난 기간의 교사·교실은 다른 강좌가 쓸 수 있고, 남아 있는 기간은 못 쓴다
    db.commit()
    assert upload(db, row(강좌명="제빵", 시작일="2099-05-01")) == []
    db.commit()
    assert upload(db, row(강좌명="밴드", 요일="화")) == [
        ("existing_overlap", "H2"),
        ("existing_overlap", "I2"),
    ]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"학기코드": "2098-1"}, ("term", "A2")),
        ({"시작일": "3월"}, ("date", "B2")),
        ({"종료일": "2099-12-31"}, ("term_date", "C2")),
        ({"종료일": "2099-03-01"}, ("date_range", "C2")),
        ({"강좌명": ""}, ("course", "D2")),
        ({"강좌명": "T-1"}, ("course", "D2")),
        ({"대상학년": "4"}, ("grade", "E2")),
        ({"요일": "토"}, ("weekday", "F2")),
        ({"시간": "8"}, ("block", "G2")),
        ({"교사": "없는사람"}, ("teacher", "H2")),
        ({"교실": "없는교실"}, ("room", "I2")),
    ],
)
def test_bad_cells(
    db: Session, school: SimpleNamespace, change: dict[str, str], expected: tuple[str, str]
) -> None:
    assert expected in upload(db, row(**change))
    assert saved(db) == []


def test_overlap_inside_file(db: Session, school: SimpleNamespace) -> None:
    assert upload(db, ROW, row(강좌명="코딩")) == [("overlap", "H3"), ("overlap", "I3")]
    assert ("overlap", "D3") in upload(db, ROW, row(교사="", 교실=""))
    assert upload(db, ROW, row(요일="화", 대상학년="전체")) == [("grade", "E3")]
    assert upload(db, ROW, row(요일="화", 종료일="2099-05-30")) == [("multiple_dates", "B3")]


def test_period_sheet_goes_up_to_eleven(db: Session, seed: SimpleNamespace) -> None:
    hours = [("기본", str(n), f"{8 + n:02}:00", f"{8 + n:02}:50") for n in range(1, 13)]
    assert ("term_period", "G2") in upload(db, ROW)
    db.commit()
    content = {"학기": [("2099-1", "2099-03-01", "2099-07-31")]}
    assert upload(db, ROW, **content, 교시=hours) == [("period", "B13")]
    db.commit()
    assert upload(db, ROW, **content, 교시=hours[:11]) == []


def test_group_sheet_cannot_take_course_name(db: Session, school: SimpleNamespace) -> None:
    db.commit()
    assert upload(db, ROW) == []
    db.commit()
    taken = [("로봇 제작", "반", "1", "1반", "", "")]
    assert ("afterschool", "A2") in upload(db, ROW, 그룹=taken)
