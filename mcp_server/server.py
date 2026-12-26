"""One local stdio process per credential. Never expose raw workbooks."""

import base64
import inspect
import re
import secrets
from functools import wraps
from io import BytesIO
from threading import Lock
from time import monotonic
from unicodedata import normalize

from mcp.server.fastmcp import FastMCP
from openpyxl import Workbook
from sqlalchemy import select

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.models.tables import Group, GroupType, Room, Subject, Teacher, Term, WriteSource
from app.services.maintenance import MaintenanceActive
from app.services.timetable_import import ImportConflicts
from app.services.timetable_xlsx import DAYS, HEADERS, MAX_ROWS, SHEET
from app.services.workbook_import import (
    AFTERSCHOOL_HEADERS,
    AFTERSCHOOL_SHEET,
    BLOCK_NAMES,
    GRADES,
    StalePreview,
    commit_upload,
    preview_upload,
)
from mcp_server.tokens import authenticate

mcp = FastMCP("timecode")
# One successful preview per (user ID, token ID).
_previews = {}
_preview_lock = Lock()


class InvalidRows(ValueError):
    pass


def guarded(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            with SessionLocal() as db:
                actor, token_id = authenticate(db)
                return fn(*args, **kwargs, db=db, actor=(actor.id, token_id))
        except PermissionError:
            return {"error": "unauthorized"}
        except MaintenanceActive:
            return {"error": "maintenance"}
        except InvalidRows:
            return {"error": "invalid_or_private_data"}
        except (StalePreview, ImportConflicts):
            return {"error": "validate_again"}
        except Exception:
            # DB exceptions can include bound parameters containing PII.
            return {"error": "operation_failed"}

    sig = inspect.signature(fn)
    call.__signature__ = sig.replace(
        parameters=[p for p in sig.parameters.values() if p.name not in {"db", "actor"}]
    )
    return call


def safe(value):
    if not isinstance(value, str) or len(value) > 128 or "@" in normalize("NFKC", value):
        raise InvalidRows
    if value.lstrip().startswith(("=", "+", "-")) or not value.isprintable():
        raise InvalidRows
    return value


def references(db):
    def values(column, *conditions):
        return [safe(v) for v in db.scalars(select(column).where(*conditions).order_by(column))]

    teachers = [f"T{i}" for i in db.scalars(select(Teacher.id).order_by(Teacher.id))]
    return {
        "학기코드": values(Term.code),
        "그룹코드": values(Group.code, Group.type == GroupType.class_),
        "과목": values(Subject.name),
        "교실": values(Room.name),
        "교사": teachers,
    }


def course_cells(row, refs):
    """방과후 행. 양식에 없는 열(학생 이름 등)이 있으면 거부한다."""
    if not isinstance(row, dict) or set(row) - set(AFTERSCHOOL_HEADERS):
        raise InvalidRows
    grade = row.get("대상학년", "")
    values = {k: safe(row.get(k, "")) for k in AFTERSCHOOL_HEADERS if k != "대상학년"}
    values["대상학년"] = safe(str(grade) if type(grade) is int else grade)
    for key in ("학기코드", "교실"):
        if values[key] and values[key] not in refs[key]:
            raise InvalidRows
    if (
        any(
            values[k] and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", values[k])
            for k in ("시작일", "종료일")
        )
        or values["대상학년"] not in GRADES
        or (values["요일"] and values["요일"] not in DAYS)
        or (values["시간"] and values["시간"] not in BLOCK_NAMES)
        or any(a.strip() not in refs["교사"] for a in values["교사"].split(",") if values["교사"])
    ):
        raise InvalidRows
    return [values[k] for k in AFTERSCHOOL_HEADERS]


def workbook(rows, db, courses=None):
    courses = [] if courses is None else courses
    for given in (rows, courses):
        if not isinstance(given, list) or len(given) > MAX_ROWS:
            raise InvalidRows
    refs = {key: set(values) for key, values in references(db).items()}
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET
    sheet.append(HEADERS)
    for row in rows:
        if not isinstance(row, dict) or set(row) - set(HEADERS):
            raise InvalidRows
        cells = [
            safe(str(row[k]) if k == "교시" and type(row.get(k)) is int else row.get(k, ""))
            for k in HEADERS
        ]
        for key in ("학기코드", "그룹코드", "과목", "교실"):
            value = cells[HEADERS.index(key)]
            if value and value not in refs[key]:
                raise InvalidRows
        if (
            cells[1]
            and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", cells[1])
            or cells[2]
            and cells[2] not in DAYS
            or cells[3]
            and not re.fullmatch(r"[0-9]{1,2}", cells[3])
        ):
            raise InvalidRows
        aliases = [a.strip() for a in cells[6].split(",")] if cells[6] else []
        if any(a not in refs["교사"] for a in aliases):
            raise InvalidRows
        sheet.append(cells)
    extra = book.create_sheet(AFTERSCHOOL_SHEET)
    extra.append(AFTERSCHOOL_HEADERS)
    for row in courses:
        extra.append(course_cells(row, refs))
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


@mcp.tool()
@guarded
def get_template_schema(*, db, actor) -> dict[str, object]:
    """기본시간표와 방과후 시트의 열, 요일, 교시 범위를 조회한다. 학생 이름은 받지 않는다."""
    return {
        "sheet": SHEET,
        "columns": list(HEADERS),
        "days": list(DAYS),
        "max_period": get_settings().max_period,
        "date": "YYYY-MM-DD",
        "teacher": "T1,T2",
        "afterschool": {
            "sheet": AFTERSCHOOL_SHEET,
            "columns": list(AFTERSCHOOL_HEADERS),
            "blocks": list(BLOCK_NAMES),
            "grades": [g for g in GRADES if g],
        },
    }


@mcp.tool()
@guarded
def get_reference_data(*, db, actor) -> dict[str, object]:
    """허용된 기준값과 교사 별칭만 반환한다."""
    return references(db)


@mcp.tool()
@guarded
def export_template(
    rows: list[dict[str, object]] | None = None,
    courses: list[dict[str, object]] | None = None,
    *,
    db,
    actor,
) -> dict[str, object]:
    """기본시간표(rows)·방과후(courses) 행을 별칭 그대로 XLSX로 내보낸다. 생략하면 빈 양식."""
    data = workbook([] if rows is None else rows, db, courses)
    return {"filename": "timetable.xlsx", "base64": base64.b64encode(data).decode()}


@mcp.tool()
@guarded
def validate_rows(
    rows: list[dict[str, object]] | None = None,
    courses: list[dict[str, object]] | None = None,
    *,
    db,
    actor,
) -> dict[str, object]:
    """기본시간표(rows)·방과후(courses) 행(열 이름이 키)을 검증하고 preview_id를 발급한다."""
    data = workbook([] if rows is None else rows, db, courses)
    issues, revision = preview_upload(
        db, data, get_settings().max_period, None, source=WriteSource.mcp
    )
    if issues:
        return {
            "violations": [
                {"sheet": i.sheet, "row": i.row, "cell": i.cell, "code": i.code} for i in issues
            ]
        }
    key = secrets.token_urlsafe(24)
    with _preview_lock:
        now = monotonic()
        for owner, pending in list(_previews.items()):
            if pending[3] <= now:
                del _previews[owner]
        _previews[actor] = (key, data, revision, now + 900)
    return {"violations": [], "preview_id": key}


@mcp.tool()
@guarded
def upload_timetable(preview_id: str, *, db, actor) -> dict[str, object]:
    """사용자 승인 후 검증된 시간표를 한 번 저장한다."""
    with _preview_lock:
        preview = _previews.get(actor)
        if not preview or preview[0] != preview_id:
            return {"error": "validate_again"}
        del _previews[actor]
    if monotonic() >= preview[3]:
        return {"error": "validate_again"}
    batch, counts = commit_upload(
        db,
        BytesIO(preview[1]),
        user_id=actor[0],
        token_id=actor[1],
        max_period=get_settings().max_period,
        term_code=None,
        preview_revision=preview[2],
        source=WriteSource.mcp,
    )
    return {"batch_id": batch, "row_counts": counts}


if __name__ == "__main__":
    mcp.run(transport="stdio")
