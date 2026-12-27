"""Parse the BSSM 기본시간표 sheet and validate an import before any writes."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from io import BytesIO
from typing import BinaryIO
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

SHEET = "기본시간표"
HEADERS = ("학기코드", "적용시작일", "요일", "교시", "그룹코드", "과목", "교사", "교실")
DAYS = {"월": 1, "화": 2, "수": 3, "목": 4, "금": 5}
CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]*)")
MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
OFFICE_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_XML_BYTES = 10 * 1024 * 1024
MAX_ROWS = 5000


@dataclass(frozen=True)
class Issue:
    row: int | None
    cell: str | None
    code: str
    message: str
    sheet: str = SHEET


@dataclass(frozen=True)
class Term:
    id: int
    start: date
    end: date
    periods: frozenset[int]


@dataclass(frozen=True)
class ClassGroup:
    id: int
    home_room_id: int | None = None


@dataclass(frozen=True)
class References:
    terms: Mapping[str, Term]
    classes: Mapping[str, ClassGroup]
    subjects: Mapping[str, int]
    teachers: Mapping[str, int]
    rooms: Mapping[str, int]
    ambiguous_teachers: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Slot:
    row: int
    term_id: int
    effective_from: date
    weekday: int
    period_number: int
    group_id: int
    subject_id: int
    teacher_ids: tuple[int, ...]
    room_id: int | None
    use_home_room: bool = False
    effective_to: date | None = None  # 방과후 강좌만. 정규는 다음 업로드까지 이어진다


@dataclass(frozen=True)
class Validation:
    slots: tuple[Slot, ...] = ()
    errors: tuple[Issue, ...] = ()
    warnings: tuple[Issue, ...] = ()


class InvalidWorkbook(ValueError):
    pass


class WorkbookXML(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise InvalidWorkbook("XLSX에 허용되지 않는 XML 선언이 있습니다.")


def read_xml(book: ZipFile, name: str) -> ET.Element:
    if book.getinfo(name).file_size > MAX_XML_BYTES:
        raise InvalidWorkbook("XLSX 시트가 허용 크기를 초과했습니다.")
    return ET.fromstring(book.read(name), parser=ET.XMLParser(target=WorkbookXML()))


def cell_text(node: ET.Element) -> str:
    return "".join(
        child.text or "" for child in node.findall(f"{MAIN}t") + node.findall(f"{MAIN}r/{MAIN}t")
    )


def worksheet_rows(
    content: bytes, sheet_name: str = SHEET, *, optional: bool = False
) -> tuple[dict[int, dict[str, tuple[str, str]]], bool]:
    with ZipFile(BytesIO(content)) as book:
        workbook = read_xml(book, "xl/workbook.xml")
        sheets = workbook.findall(f"{MAIN}sheets/{MAIN}sheet")
        sheet = next((item for item in sheets if item.get("name") == sheet_name), None)
        if sheet is None:
            if optional:
                return {}, False
            raise InvalidWorkbook(f"'{sheet_name}' 시트가 필요합니다.")

        rels = read_xml(book, "xl/_rels/workbook.xml.rels")
        relation = next(
            (
                rel
                for rel in rels.findall(f"{PACKAGE_REL}Relationship")
                if rel.get("Id") == sheet.get(f"{OFFICE_REL}id")
            ),
            None,
        )
        if (
            relation is None
            or relation.get("TargetMode") == "External"
            or not relation.get("Type", "").endswith("/worksheet")
        ):
            raise InvalidWorkbook("기본시간표 시트 경로를 확인할 수 없습니다.")
        target = relation.get("Target", "")
        path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else f"xl/{target}")
        if not path.startswith("xl/"):
            raise InvalidWorkbook("기본시간표 시트 경로가 잘못되었습니다.")

        shared = []
        if "xl/sharedStrings.xml" in book.namelist():
            shared = [
                cell_text(item)
                for item in read_xml(book, "xl/sharedStrings.xml").findall(f"{MAIN}si")
            ]
        rows = {}
        seen = set()
        for cell in read_xml(book, path).findall(f"{MAIN}sheetData/{MAIN}row/{MAIN}c"):
            match = CELL.fullmatch(cell.get("r", ""))
            if match is None:
                raise InvalidWorkbook("셀 주소가 올바르지 않습니다.")
            if match[0] in seen:
                raise InvalidWorkbook("같은 주소의 셀이 중복되었습니다.")
            seen.add(match[0])
            column, row_number = match.groups()
            row = int(row_number)
            kind = cell.get("t", "n")
            value = cell.findtext(f"{MAIN}v", "")
            if cell.find(f"{MAIN}f") is not None:
                kind = "formula"
            elif kind == "inlineStr":
                inline = cell.find(f"{MAIN}is")
                value = cell_text(inline) if inline is not None else ""
            elif kind == "s":
                if not value.isascii() or not value.isdecimal() or len(value) > 8:
                    raise InvalidWorkbook("문자열 셀 참조가 올바르지 않습니다.")
                value = shared[int(value)]
            if value or kind in ("formula", "e"):
                rows.setdefault(row, {})[column] = (kind, value.strip())
                if len(rows) > MAX_ROWS + 1:
                    raise InvalidWorkbook("업로드할 수 있는 행 수를 초과했습니다.")

        properties = workbook.find(f"{MAIN}workbookPr")
        epoch_1904 = properties is not None and properties.get("date1904") in ("1", "true")
        return rows, epoch_1904


def parse_date(value: str, kind: str, epoch_1904: bool) -> date:
    if kind == "n" and value.isascii() and value.isdecimal() and len(value) < 8:
        serial = int(value)
        if not epoch_1904 and serial == 60:
            raise ValueError("invalid Excel leap day")
        if epoch_1904:
            return date(1904, 1, 1) + timedelta(days=serial)
        return date(1899, 12, 31) + timedelta(days=serial - (serial > 60))
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return date.fromisoformat(value)
    if kind == "d" and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T00:00:00(?:\.0+)?", value):
        return date.fromisoformat(value[:10])
    raise ValueError("invalid date")


def validate_xlsx(upload: BinaryIO, references: References, *, max_period: int = 7) -> Validation:
    content = upload.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        return Validation(errors=(Issue(None, None, "file_size", "XLSX는 최대 5 MiB입니다."),))
    try:
        rows, epoch_1904 = worksheet_rows(content)
    except InvalidWorkbook as exc:
        return Validation(errors=(Issue(None, None, "workbook", str(exc)),))
    except (BadZipFile, ET.ParseError, KeyError, IndexError, OSError, RuntimeError, ValueError):
        return Validation(errors=(Issue(None, None, "xlsx", "XLSX 파일을 읽을 수 없습니다."),))

    return validate_slot_rows(rows, epoch_1904, references, max_period=max_period)


def validate_slot_rows(rows, epoch_1904, references, *, max_period=7) -> Validation:
    errors = []
    warnings = []
    slots = []
    header = rows.pop(1, {})
    for column, expected in zip("ABCDEFGH", HEADERS, strict=True):
        kind, value = header.get(column, ("", ""))
        if value != expected or kind in ("formula", "e"):
            errors.append(Issue(1, f"{column}1", "header", f"'{expected}' 열이 필요합니다."))
    if errors:
        return Validation(errors=tuple(errors))

    if not rows:
        return Validation(errors=(Issue(2, "A2", "empty", "시간표 행이 필요합니다."),))

    occupied = {}
    start_dates = {}
    period_limit = min(max_period, 7)
    for row, cells in sorted(rows.items()):
        row_errors = []

        def add(column: str, code: str, message: str, *, number=row, issues=row_errors) -> None:
            if not any(issue.cell == f"{column}{number}" for issue in issues):
                issues.append(Issue(number, f"{column}{number}", code, message))

        for column, (kind, _) in cells.items():
            if column not in "ABCDEFGH" or len(column) != 1:
                add(column, "column", "양식에 없는 열입니다.")
            elif kind in ("formula", "e", "b"):
                add(column, "value_type", "셀에 직접 입력한 값이 필요합니다.")
        invalid_columns = {issue.cell.rstrip("0123456789") for issue in row_errors}

        term_code, start, day, period_text, class_code, subject, teachers, room = (
            cells.get(column, ("", ""))[1] for column in "ABCDEFGH"
        )
        term = references.terms.get(term_code)
        if term is None:
            add("A", "term", "등록된 학기코드가 필요합니다.")
        try:
            effective = parse_date(start, cells.get("B", ("", ""))[0], epoch_1904)
            if term and not term.start <= effective <= term.end:
                add("B", "term_date", "적용시작일은 학기 기간 안에 있어야 합니다.")
        except (ValueError, OverflowError):
            effective = None
            add("B", "date", "적용시작일은 YYYY-MM-DD 날짜여야 합니다.")
        if day not in DAYS:
            add("C", "weekday", "요일은 월~금만 허용합니다.")
        period = int(period_text) if re.fullmatch(r"[0-9]{1,2}", period_text) else 0
        if not 1 <= period <= period_limit:
            add("D", "period", f"정규 1~{period_limit}교시만 허용합니다.")
        elif term and period not in term.periods:
            add("D", "term_period", "학기 기본 교시표에 없는 교시입니다.")
        group = references.classes.get(class_code)
        if group is None:
            add("E", "class", "등록된 단일 학급 코드를 입력하세요.")
        subject_id = references.subjects.get(subject)
        if subject_id is None:
            add("F", "subject", "등록된 과목이 필요합니다.")
        teacher_ids = []
        if teachers:
            names = [name.strip() for name in teachers.split(",")]
            if references.ambiguous_teachers.intersection(names):
                add("G", "ambiguous_teacher", "동명이인이 있어 담당 교사를 구분할 수 없습니다.")
            elif any(name not in references.teachers for name in names):
                add("G", "teacher", "등록된 교사 이름을 입력하세요.")
            else:
                teacher_ids = [references.teachers[name] for name in names]
                if len(teacher_ids) != len(set(teacher_ids)):
                    add("G", "duplicate_teacher", "한 칸에 동일한 교사를 중복 지정할 수 없습니다.")
        elif "G" not in invalid_columns:
            warnings.append(Issue(row, f"G{row}", "no_teacher", "담당 교사가 비어 있습니다."))
        room_id = references.rooms.get(room) if room else group.home_room_id if group else None
        if room and room_id is None:
            add("H", "room", "등록된 교실을 입력하세요.")
        if row_errors:
            errors.extend(row_errors)
            continue

        slot = Slot(
            row,
            term.id,
            effective,
            DAYS[day],
            period,
            group.id,
            subject_id,
            tuple(teacher_ids),
            room_id,
            use_home_room=not room,
        )
        class_key = (slot.term_id, slot.group_id)
        if start_dates.setdefault(class_key, slot.effective_from) != slot.effective_from:
            add("B", "multiple_start_dates", "한 업로드에서 학급별 적용시작일은 하나여야 합니다.")
        dimensions = [("E", slot.group_id), *(("G", teacher) for teacher in slot.teacher_ids)]
        if room_id is not None:
            dimensions.append(("H", room_id))
        for column, resource in dimensions:
            key = (slot.term_id, slot.weekday, period, column, resource)
            if key in occupied:
                add(column, "overlap", f"{occupied[key]}행 시간표와 겹칩니다.")
            else:
                occupied[key] = row
        errors.extend(row_errors)
        slots.append(slot)

    return Validation(tuple(slots) if not errors else (), tuple(errors), tuple(warnings))
