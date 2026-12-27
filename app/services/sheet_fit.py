"""학교가 쓰던 시간표 엑셀을 기본시간표 양식의 줄로 바꾼다.

셀 하나하나에서 요일·교시·학급·과목·교사·교실이 어디 적혔는지는 모델(cell_tagger)이 찾고,
표 모양(목록형·격자형)에 따라 이어 붙이는 일은 여기서 규칙으로 한다. 기준 데이터에 없는 이름은
마음대로 고치지 않고 원본 그대로 두고 비슷한 이름만 알려 준다.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session

from app.ai.model import Parsed, cell_tagger
from app.ai.values import key, parse_groups, parse_periods, parse_weekday
from app.core.config import get_settings
from app.schemas.assistant import SheetExport, SheetFit, SheetRow, UnknownValue
from app.services.assistant import Names
from app.services.common import InvalidError
from app.services.timetable_xlsx import HEADERS, MAX_FILE_BYTES, MAX_ROWS, MAX_XML_BYTES, SHEET

MAX_CELLS = 40_000
Position = tuple[int, int]  # (행, 열)
Tagger = Callable[[str], Parsed]

# 목록형 머리글 (띄어쓰기·기호 뺀 것)
COLUMNS = {
    "요일": "DAY",
    "교시": "PERIOD",
    "시간": "PERIOD",
    "학급": "GROUP",
    "학반": "GROUP",
    "그룹": "GROUP",
    "그룹코드": "GROUP",
    "학년반": "GROUP",
    "학년": "GRADE",
    "반": "CLASS",
    "과목": "SUBJECT",
    "과목명": "SUBJECT",
    "교과목": "SUBJECT",
    "교과": "SUBJECT",
    "교사": "TEACHER",
    "교사명": "TEACHER",
    "담당교사": "TEACHER",
    "담당": "TEACHER",
    "선생님": "TEACHER",
    "교실": "ROOM",
    "장소": "ROOM",
    "강의실": "ROOM",
    "수업교실": "ROOM",
}
# 격자의 왼쪽 위 칸. 학교 시간표 프로그램이 내보내는 교사별·학급별 전체표
CORNERS = {"교사": "TEACHER", "학급": "GROUP"}
FIELDS = {"GROUP": "group", "SUBJECT": "subject", "TEACHER": "teacher", "ROOM": "room"}


@dataclass
class Sheet:
    name: str
    cells: dict[Position, str]  # 합쳐진 칸은 모두 같은 글자로 채운다
    anchors: dict[Position, Position] = field(default_factory=dict)  # 합쳐진 칸 → 왼쪽 위 칸


@dataclass
class Found:
    """엑셀에서 찾은 수업 하나"""

    source: str
    day: str
    period: int
    group: str
    subject: str
    teachers: list[str]
    room: str = ""


def _text(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    # 엑셀은 줄바꿈의 \r을 _x000D_로 적어 두기도 한다
    return str(value).replace("_x000D_", "").strip() if value is not None else ""


def read_sheets(content: bytes) -> list[Sheet]:
    if len(content) > MAX_FILE_BYTES:
        raise InvalidError("엑셀 파일은 5MB까지 올릴 수 있습니다")
    try:
        with ZipFile(BytesIO(content)) as book:  # 압축을 풀면 커지는 파일을 미리 막는다
            if sum(i.file_size for i in book.infolist()) > 3 * MAX_XML_BYTES:
                raise InvalidError("엑셀 내용이 너무 큽니다")
        book = load_workbook(BytesIO(content), data_only=True, keep_links=False)
    except (BadZipFile, KeyError, ValueError, OSError, TypeError, IndexError, SyntaxError) as e:
        raise InvalidError("엑셀(xlsx) 파일을 읽을 수 없습니다") from e

    sheets, count = [], 0
    for page in book.worksheets:
        if page.sheet_state != "visible":
            continue
        cells = {
            (c.row, c.column): text
            for row in page.iter_rows()
            for c in row
            if (text := _text(c.value))
        }
        anchors = {}
        for area in page.merged_cells.ranges:
            top = (area.min_row, area.min_col)
            if top not in cells or area.size["rows"] * area.size["columns"] > 2000:
                continue
            for r in range(area.min_row, area.max_row + 1):
                for c in range(area.min_col, area.max_col + 1):
                    cells[r, c] = cells[top]
                    anchors[r, c] = top
        count += len(cells)
        if count > MAX_CELLS:
            raise InvalidError("엑셀 내용이 너무 큽니다")
        if cells:
            sheets.append(Sheet(page.title, cells, anchors))
    return sheets


def _group_text(text: str) -> str:
    refs = parse_groups(text)
    return f"{refs[0].grade}-{refs[0].number}" if len(refs) == 1 and refs[0].number else ""


class Reader:
    def __init__(self, tagger: Tagger, max_period: int):
        self.tagger, self.max_period = tagger, max_period
        self.cache: dict[str, dict[str, list[str]]] = {}
        self.notes: list[str] = []

    def tags(self, text: str) -> dict[str, list[str]]:
        """셀 글자 → {꼬리표: [값들]}. 같은 글자가 많아서 기억해 둔다."""
        if text not in self.cache:
            found: dict[str, list[str]] = {}
            for span in self.tagger(text).spans:
                value: object = span.text.strip()
                if span.label == "DAY":
                    value = parse_weekday(span.text)
                elif span.label == "PERIOD":
                    value = next(iter(parse_periods(span.text, 12)), None)
                elif span.label == "GROUP":
                    value = _group_text(span.text)
                if value:
                    found.setdefault(span.label, []).append(str(value))
            self.cache[text] = found
        return self.cache[text]

    # ---------- 목록형: 한 줄에 수업 하나 ----------
    def table(self, sheet: Sheet) -> list[Found] | None:
        rows: dict[int, dict[int, str]] = {}
        for (r, c), text in sheet.cells.items():
            rows.setdefault(r, {})[c] = text
        for head, line in sorted(rows.items()):
            columns: dict[str, int] = {}
            for c, text in sorted(line.items()):
                if name := COLUMNS.get(key(text)):
                    columns.setdefault(name, c)
            grouped = "GROUP" in columns or {"GRADE", "CLASS"} <= columns.keys()
            if {"DAY", "PERIOD", "SUBJECT"} <= columns.keys() and grouped:
                return self._table_rows(sheet, rows, head, columns)
        return None

    def _table_rows(self, sheet, rows, head: int, columns: dict[str, int]) -> list[Found]:
        out: list[Found] = []
        last: dict[str, str] = {}
        for r in sorted(r for r in rows if r > head):
            value = {name: rows[r].get(c, "") for name, c in columns.items()}
            if not value["SUBJECT"]:
                continue
            for name in ("DAY", "PERIOD", "GROUP", "GRADE", "CLASS"):  # 위와 같으면 비워 둔 칸
                value[name] = last[name] = value.get(name) or last.get(name, "")
            grade, number = (re.sub(r"\D", "", value[n]) for n in ("GRADE", "CLASS"))
            group = _group_text(value["GROUP"]) or value["GROUP"]
            if not group and grade and number:
                group = f"{grade}-{int(number)}"
            teachers = [t.strip() for t in re.split(r"[,/·\n]", value.get("TEACHER", ""))]
            self._keep(
                out,
                Found(
                    source=f"{sheet.name}!{get_column_letter(columns['SUBJECT'])}{r}",
                    day=parse_weekday(value["DAY"]) or "",
                    period=next(iter(parse_periods(value["PERIOD"], 12)), 0),
                    group=group,
                    subject=value["SUBJECT"],
                    teachers=[t for t in teachers if t],
                    room=value.get("ROOM", ""),
                ),
            )
        return out

    # ---------- 전체표: 한 줄에 교사나 학급 하나, 위에 요일과 교시 ----------
    def overview(self, sheet: Sheet) -> list[Found] | None:
        """모양이 정해져 있어 모델 없이 읽는다. 조금이라도 다르면 None을 돌려 격자형으로 넘긴다."""
        corner = next(
            (at for at, text in sorted(sheet.cells.items()) if key(text) in CORNERS), None
        )
        if corner is None:
            return None
        top, left = corner
        kind = CORNERS[key(sheet.cells[corner])]
        columns: dict[int, tuple[str, int]] = {}
        for (r, c), text in sheet.cells.items():
            number = sheet.cells.get((top + 1, c), "")
            if r == top and c > left and text in set("월화수목금") and number.isdecimal():
                columns[c] = (text, int(number))
        lessons = {at: t for at, t in sheet.cells.items() if at[0] > top + 1 and at[1] in columns}
        if not lessons or any("\n" not in text for text in lessons.values()):
            return None

        out: list[Found] = []
        for (r, c), text in sorted(lessons.items()):
            head = sheet.cells.get((r, left), "")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if kind == "TEACHER":  # '김선생(12)'의 12는 시수
                group, subject = _group_text(lines[0]), lines[1]
                teacher = re.sub(r"\s*\(\d+\)$", "", head)
            else:
                group, subject, teacher = _group_text(head), lines[0], lines[1]
            if not group:
                return None
            day, period = columns[c]
            self._keep(
                out,
                Found(
                    source=f"{sheet.name}!{get_column_letter(c)}{r}",
                    day=day,
                    period=period,
                    group=group,
                    subject=subject,
                    teachers=[t.strip() for t in re.split(r"[,/·]", teacher) if t.strip()],
                    room=lines[2] if len(lines) > 2 else "",
                ),
            )
        return out

    # ---------- 격자형: 요일·교시·학급이 가장자리에 있다 ----------
    def grid(self, sheet: Sheet) -> list[Found]:
        tags = {at: self.tags(text) for at, text in sheet.cells.items()}
        lessons = {at for at, t in tags.items() if "SUBJECT" in t}
        # 과목 칸 바로 아래에 교사·교실만 따로 적은 칸. 머리글로 쓰지 않는다
        extras: set[Position] = set()
        belongs: dict[Position, list[Position]] = {}
        for r, c in sorted(lessons):
            below = r + 1
            while (below, c) not in lessons and tags.get((below, c)):
                only = tags[below, c].keys()
                if not only <= {"TEACHER", "ROOM"}:
                    break
                extras.add((below, c))
                belongs.setdefault((r, c), []).append((below, c))
                below += 1

        heads: dict[str, list[Position]] = {}
        for at, t in tags.items():
            if at not in lessons and at not in extras:
                for name in t:
                    heads.setdefault(name, []).append(at)

        def near(name: str, at: Position) -> str:
            """같은 열의 위쪽, 같은 줄의 왼쪽 순으로 가장 가까운 머리글"""
            r, c = at
            above = [p for p in heads.get(name, ()) if p[1] == c and p[0] < r]
            left = [p for p in heads.get(name, ()) if p[0] == r and p[1] < c]
            best = max(above, default=None) or max(left, default=None)
            return tags[best][name][0] if best else ""

        top = min((r for r, _ in lessons), default=0)

        def title(name: str) -> str:
            """시트 이름이나 표 위 제목에 하나만 적혀 있으면 표 전체에 쓴다"""
            named = self.tags(sheet.name).get(name, [])
            written = {tags[p][name][0] for p in heads.get(name, ()) if p[0] < top}
            return named[0] if named else written.pop() if len(written) == 1 else ""

        titles = {name: title(name) for name in ("GROUP", "TEACHER", "ROOM")}
        if titles["GROUP"]:
            titles["TEACHER"] = ""  # 학급 시간표 제목의 교사는 담임이라 수업 교사가 아니다
        out: list[Found] = []
        for at in sorted(lessons):
            own = dict(tags[at])
            for extra in belongs.get(at, ()):
                for name, values in tags[extra].items():
                    own.setdefault(name, values)

            def value(name: str, own=own, at=at) -> str:
                return (own.get(name) or [""])[0] or near(name, at) or titles.get(name, "")

            teachers = own.get("TEACHER") or [t for t in [value("TEACHER")] if t]
            self._keep(
                out,
                Found(
                    source=f"{sheet.name}!{get_column_letter(at[1])}{at[0]}",
                    day=value("DAY"),
                    period=int(value("PERIOD") or 0),
                    group=value("GROUP"),
                    subject=own["SUBJECT"][0],
                    teachers=teachers,
                    room=value("ROOM"),
                ),
            )
        return out

    def _keep(self, out: list[Found], found: Found) -> None:
        missing = [
            name
            for name, value in (("요일", found.day), ("교시", found.period), ("학급", found.group))
            if not value
        ]
        if missing:
            self.notes.append(f"{found.source} '{found.subject}': {'·'.join(missing)}을 못 찾음")
        elif found.period > self.max_period:
            self.notes.append(f"{found.source} '{found.subject}': {found.period}교시는 양식 밖")
        else:
            out.append(found)


def merge(items: Iterable[Found]) -> list[Found]:
    """학급별 시트와 교사별 시트에 같은 수업이 두 번 나오면 하나로 합친다"""
    merged: dict[tuple, Found] = {}
    for f in items:
        at = (f.day, f.period, key(f.group), key(f.subject))
        if at not in merged:
            merged[at] = f
            continue
        old = merged[at]
        old.teachers += [t for t in f.teachers if key(t) not in map(key, old.teachers)]
        old.room = old.room or f.room
    return list(merged.values())


def _suggest(text: str, known: Iterable[str]) -> list[str]:
    def close(name: str) -> float:
        a, b = key(text), key(name)
        # '확통'처럼 줄인 말: 글자가 순서대로 다 들어 있으면 가깝게 본다
        rest = iter(b)
        short = len(a) > 1 and all(ch in rest for ch in a)
        return max(SequenceMatcher(None, a, b).ratio(), 0.7 if short else 0)

    ranked = sorted(((close(n), n) for n in known), key=lambda x: (-x[0], x[1]))
    return [name for ratio, name in ranked[:3] if ratio >= 0.5]


def fit(db: Session, content: bytes, tagger: Tagger | None = None) -> SheetFit:
    """엑셀 → 양식의 줄들. 저장하지 않는다."""
    reader = Reader(tagger or cell_tagger(), get_settings().max_period)
    found: list[Found] = []
    for sheet in read_sheets(content):
        rows = reader.table(sheet)
        if rows is None:
            rows = reader.overview(sheet)
        found += reader.grid(sheet) if rows is None else rows
    found = merge(found)
    if len(found) > MAX_ROWS:
        raise InvalidError(f"수업이 너무 많습니다. {MAX_ROWS}건까지 바꿀 수 있습니다")

    names = Names.load(db)
    known = {
        "group": {key(n): g.code for g in names.classes for n in (g.name, g.code)},
        "subject": {key(n): n for n in names.subjects.values()},
        "teacher": {key(n): n for n in names.teachers.values()},
        "room": {key(n): n for n in names.rooms.values()},
    }
    unknown: Counter[tuple[str, str]] = Counter()

    cut: dict[str, str] = {}

    def match(kind: str, text: str) -> str:
        if not text:
            return ""
        name = known[kind].get(key(text))
        if name is None and kind == "teacher" and len(key(text)) > 1:
            # 학급표는 칸이 좁아 이름을 앞 두 글자만 적는다. 한 명뿐일 때만 채우고 알려 준다
            whole = [n for k, n in known[kind].items() if k.startswith(key(text))]
            if len(whole) == 1:
                name = cut[text] = whole[0]
        if name is None:
            unknown[kind, text] += 1
        return name or text

    order = {day: i for i, day in enumerate("월화수목금")}
    rows = [
        SheetRow(
            source=f.source[:200],
            day=f.day,
            period=f.period,
            group=match("group", f.group)[:100],
            subject=match("subject", f.subject)[:100],
            teacher=", ".join(match("teacher", t) for t in f.teachers)[:200],
            room=match("room", f.room)[:100],
        )
        for f in found
    ]
    if cut:
        pairs = ", ".join(f"{a} → {b}" for a, b in sorted(cut.items()))
        reader.notes.insert(0, f"잘린 교사 이름을 채웠어요. 확인해 주세요: {pairs}")
    rows.sort(key=lambda x: (x.group, order[x.day], x.period))
    return SheetFit(
        rows=rows,
        unknown=[
            UnknownValue(
                field=kind,
                text=text,
                count=n,
                suggestions=_suggest(text, set(known[kind].values())),
            )
            for (kind, text), n in sorted(unknown.items(), key=lambda x: (x[0][0], -x[1]))
        ],
        notes=reader.notes[:200],
    )


def export(data: SheetExport) -> bytes:
    """확인을 마친 줄들 → 기본시간표 양식 xlsx (업로드 검증·저장에 그대로 쓴다)"""
    book = Workbook()
    page = book.active
    page.title = SHEET
    page.append(HEADERS)
    for row in data.rows:
        page.append(
            [
                data.term_code,
                data.effective_from.isoformat(),
                row.day,
                str(row.period),
                row.group,
                row.subject,
                ", ".join(t.strip() for t in row.teacher.split(",") if t.strip()),
                row.room,
            ]
        )
        for cell in page[page.max_row]:
            if cell.value:
                cell.data_type = "s"  # =로 시작해도 수식이 되지 않게
            else:
                cell.value = None
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()
