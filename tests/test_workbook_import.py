from datetime import UTC, date, datetime
from io import BytesIO
from xml.sax.saxutils import escape
from zipfile import ZipFile

from fastapi.testclient import TestClient
from sqlalchemy import JSON, create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.db import get_db
from app.core.security import CurrentUser, get_admin_user
from app.main import app
from app.models.base import Base
from app.models.tables import (
    BaseSlot,
    ChangeLog,
    Group,
    GroupParent,
    GroupType,
    ImportBatch,
    Period,
    PeriodSet,
    Room,
    Roster,
    SlotGroup,
    SlotTeacher,
    Subject,
    SystemSetting,
    Teacher,
    Term,
    User,
)
from app.services import workbook_import
from app.services.timetable_xlsx import HEADERS as SLOT_HEADERS
from app.services.workbook_import import AFTERSCHOOL_HEADERS, AFTERSCHOOL_SHEET, HEADERS


def workbook(period="1", starts="2027-03-02", *, reference_sheets=None):
    sheets = {
        "학기": [("2027-1", "2027-03-02", "2027-07-20")],
        "교시": [("기본", "1", "09:00", "09:50")],
        "교사": [("허수진", "example@bssm.hs.kr", "교사", "수학")],
        "교실": [("1-1 교실",)],
        "과목": [("수학",)],
        "그룹": [("1-1", "반", "1", "1반", "1-1 교실", "")],
        "기본시간표": [("2027-1", starts, "화", period, "1-1", "수학", "허수진", "")],
    }
    if reference_sheets is not None:
        sheets = reference_sheets
    stream = BytesIO()
    with ZipFile(stream, "w") as zip_file:
        names, relationships = [], []
        for index, (name, rows) in enumerate(sheets.items(), 1):
            names.append(f'<sheet name="{name}" r:id="r{index}"/>')
            relationships.append(
                f'<Relationship Id="r{index}" Type="local/worksheet" Target="s{index}.xml"/>'
            )
            rows_xml = []
            headers = {**HEADERS, AFTERSCHOOL_SHEET: AFTERSCHOOL_HEADERS}.get(name, SLOT_HEADERS)
            for number, row in enumerate([headers, *rows], 1):
                cells = "".join(
                    f'<c r="{chr(65 + col)}{number}" t="inlineStr">'
                    f"<is><t>{escape(value)}</t></is></c>"
                    for col, value in enumerate(row)
                )
                rows_xml.append(f'<row r="{number}">{cells}</row>')
            zip_file.writestr(
                f"xl/s{index}.xml",
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<sheetData>{''.join(rows_xml)}</sheetData></worksheet>",
            )
        zip_file.writestr(
            "xl/workbook.xml",
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{''.join(names)}</sheets></workbook>",
        )
        zip_file.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{''.join(relationships)}</Relationships>",
        )
    return stream.getvalue()


def test_dry_run_and_commit_share_validation_and_audit(monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    for model, names in (
        (SystemSetting, ("value",)),
        (User, ("roles",)),
        (Teacher, ("subjects",)),
        (ImportBatch, ("sheets", "row_counts")),
        (ChangeLog, ("before", "after")),
    ):
        for name in names:
            monkeypatch.setattr(model.__table__.c[name], "type", JSON())
    models = (
        BaseSlot,
        SlotGroup,
        SlotTeacher,
        SystemSetting,
        ChangeLog,
        ImportBatch,
        Group,
        GroupParent,
        Period,
        PeriodSet,
        Room,
        Roster,
        Subject,
        Teacher,
        Term,
        User,
    )
    Base.metadata.create_all(engine, tables=[model.__table__ for model in models])
    with Session(engine) as db, db.begin():
        db.add(
            User(
                id=1,
                email="admin@bssm.hs.kr",
                name="관리자",
                roles=["admin"],
                consented_at=datetime.now(UTC),
            )
        )

    def database():
        with Session(engine) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_admin_user,
        lambda: CurrentUser(1, "admin@bssm.hs.kr", "관리자", ["admin"]),
    )
    root = "/api/admin/import"
    with TestClient(app) as client:
        file = {"file": ("timetable.xlsx", workbook())}

        def preview(files):
            response = client.post(f"{root}/dry-run", files=files)
            assert response.json() == {"violations": []}
            return {"If-Match": response.headers["ETag"]}

        preview_headers = preview(file)
        with Session(engine) as db:
            for model in (ImportBatch, Subject, BaseSlot, ChangeLog):
                assert db.scalar(select(func.count()).select_from(model)) == 0
        invalid = client.post(f"{root}/dry-run", files={"file": ("timetable.xlsx", workbook("8"))})
        assert invalid.json()["violations"][0]["cell"] == "D2"
        assert "ETag" not in invalid.headers

        response = client.post(f"{root}/commit", files=file, headers=preview_headers)
        assert response.status_code == 200, response.json()
        batch_id = response.json()["batch_id"]
        with Session(engine) as db:
            assert db.get(ImportBatch, batch_id).committed_at
            assert db.scalar(select(BaseSlot)).period_number == 1
            logs = db.scalars(select(ChangeLog)).all()
            assert len(logs) > 1
            assert {log.batch_id for log in logs} == {batch_id}

        replacement = {"file": ("timetable.xlsx", workbook(starts="2027-04-01"))}
        stale = client.post(f"{root}/commit", files=file, headers=preview_headers)
        assert stale.status_code == 409
        assert stale.json()["violations"][0]["code"] == "stale_preview"
        updated = client.post(f"{root}/commit", files=replacement, headers=preview(replacement))
        assert updated.status_code == 200, updated.json()
        with Session(engine) as db:
            slots = db.scalars(select(BaseSlot).order_by(BaseSlot.effective_from)).all()
            assert [slot.effective_to for slot in slots] == [date(2027, 3, 31), None]

        original_insert = workbook_import.insert_slot

        def reject_after_insert(*args, **kwargs):
            original_insert(*args, **kwargs)
            raise IntegrityError("audit", {}, RuntimeError("test failure"))

        monkeypatch.setattr(workbook_import, "insert_slot", reject_after_insert)
        later = {"file": ("timetable.xlsx", workbook(starts="2027-05-01"))}
        failed = client.post(f"{root}/commit", files=later, headers=preview(later))
        assert failed.status_code == 409
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(ImportBatch)) == 2
            slots = db.scalars(select(BaseSlot).order_by(BaseSlot.effective_from)).all()
            assert [slot.effective_to for slot in slots] == [date(2027, 3, 31), None]
            assert db.scalar(select(func.count()).select_from(ChangeLog)) == len(logs) + 2
        monkeypatch.setattr(workbook_import, "insert_slot", original_insert)
        with Session(engine) as db, db.begin():
            current = db.scalar(select(BaseSlot).where(BaseSlot.effective_to.is_(None)))
            split_group = Group(code="선택A", type=GroupType.elective, grade=1, name="선택A")
            split_slot = BaseSlot(
                term_id=current.term_id,
                subject_id=current.subject_id,
                weekday=current.weekday,
                period_number=current.period_number,
                effective_from=current.effective_from,
            )
            db.add_all([split_group, split_slot])
            db.flush()
            db.add(SlotGroup(slot_id=split_slot.id, group_id=split_group.id))

        groups_only = workbook(
            reference_sheets={"그룹": [("선택A", "선택", "1", "선택A", "", "1-1")]}
        )
        response = client.post(f"{root}/dry-run", files={"file": ("groups.xlsx", groups_only)})
        assert response.json()["violations"][0]["code"] == "group_overlap"
        assert "ETag" not in response.headers

        mixed = workbook(
            reference_sheets={
                "그룹": [("선택A", "선택", "1", "선택A", "1-1 교실", "")],
                "기본시간표": [("2027-1", "2027-05-01", "화", "1", "1-1", "수학", "허수진", "")],
            }
        )
        response = client.post(f"{root}/dry-run", files={"file": ("mixed.xlsx", mixed)})
        assert any(issue["cell"] == "H2" for issue in response.json()["violations"])
        assert "ETag" not in response.headers

        ambiguous = workbook(
            reference_sheets={
                "교사": [("허수진", "second@bssm.hs.kr", "교사", "수학")],
                "기본시간표": [("2027-1", "2027-05-01", "화", "1", "1-1", "수학", "허수진", "")],
            }
        )
        response = client.post(f"{root}/dry-run", files={"file": ("teachers.xlsx", ambiguous)})
        assert any(
            issue["code"] == "ambiguous_teacher" and issue["cell"] == "G2"
            for issue in response.json()["violations"]
        )
        assert "ETag" not in response.headers

        teachers_only = workbook(
            reference_sheets={"교사": [("수정이름", "example@bssm.hs.kr", "교사", "수학")]}
        )
        rename = {"file": ("teachers.xlsx", teachers_only)}
        response = client.post(f"{root}/commit", files=rename, headers=preview(rename))
        assert response.status_code == 200, response.json()
        with Session(engine) as db:
            teacher = db.scalars(select(Teacher)).one()
            assert teacher.name == "수정이름"
            assert set(db.scalars(select(SlotTeacher.teacher_id))) == {teacher.id}
    engine.dispose()


def test_duplicate_cell_is_rejected(db):
    source = BytesIO(workbook())
    output = BytesIO()
    with ZipFile(source) as original, ZipFile(output, "w") as changed:
        for name in original.namelist():
            data = original.read(name)
            if name.endswith("s7.xml"):
                data = data.replace(b'r="B2"', b'r="A2"')
            changed.writestr(name, data)
    output.seek(0)
    result = workbook_import.plan_upload(db, output, 7, None)
    assert [issue.code for issue in result.issues] == ["xlsx"]
