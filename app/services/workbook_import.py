"""Plan workbook imports without writes, then apply the plan in a single transaction."""

import json
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import partial
from hashlib import sha256
from io import BytesIO
from typing import BinaryIO
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from sqlalchemy import Table, delete, insert, select, text, update
from sqlalchemy.orm import Session

from app.core.periods import AFTERSCHOOL_BLOCKS, AFTERSCHOOL_PERIODS, LAST_PERIOD
from app.models.tables import (
    ApiToken,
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
    RosterKind,
    SlotGroup,
    SlotTeacher,
    Subject,
    Teacher,
    Term,
    User,
    WriteSource,
)
from app.services.maintenance import require_writable
from app.services.timetable_import import (
    ImportConflicts,
    ImportTables,
    insert_slot,
    replace_class_schedule,
)
from app.services.timetable_xlsx import (
    DAYS,
    MAX_FILE_BYTES,
    SHEET,
    ClassGroup,
    InvalidWorkbook,
    Issue,
    References,
    Slot,
    parse_date,
    validate_slot_rows,
    worksheet_rows,
)
from app.services.timetable_xlsx import (
    Term as TermReference,
)

HEADERS = {
    "학기": ("학기코드", "시작일", "종료일"),
    "교시": ("교시표", "교시", "시작", "종료"),
    "과목": ("이름",),
    "교실": ("이름",),
    "교사": ("이름", "이메일", "구분", "담당과목"),
    "그룹": ("그룹코드", "유형", "학년", "이름", "홈교실", "소속반"),
}
AFTERSCHOOL_SHEET = "방과후"
AFTERSCHOOL_HEADERS = (
    "학기코드",
    "시작일",
    "종료일",
    "강좌명",
    "대상학년",
    "요일",
    "시간",
    "교사",
    "교실",
)
BLOCK_NAMES = {f"방과후{n}": n for n in AFTERSCHOOL_BLOCKS}
GRADES = {"1": 1, "2": 2, "3": 3, "전체": None, "": None}
TABLES = ImportTables(
    *(
        model.__table__
        for model in (
            BaseSlot,
            SlotGroup,
            SlotTeacher,
            ChangeLog,
            GroupParent,
        )
    )
)
GROUP_TYPES = {"반": GroupType.class_, "전공": GroupType.major, "선택": GroupType.elective}


@dataclass
class ReferenceWrite:
    table: Table
    before: dict | None
    after: dict


class ImportPlan:
    def __init__(self):
        self.issues: list[Issue] = []
        self.writes: list[ReferenceWrite] = []
        self.slots: tuple[Slot, ...] = ()
        self.courses: list[Slot] = []  # 방과후. 한 행이 두 교시라 2건씩 들어간다
        self.row_counts: dict[str, int] = {}
        self.parents: dict[int, set[int]] = defaultdict(set)
        self.parent_updates: dict[int, set[int]] = {}
        self._temp_id = -1

    def upsert(self, table, existing, key, **values):
        before = existing.get(key)
        if before is None:
            after = {"id": self._temp_id, **values}
            self._temp_id -= 1
        else:
            after = {**before, **values}
        existing[key] = after
        if after != before:
            if "version" in after:
                after["version"] += 1
            self.writes.append(ReferenceWrite(table, before, after))
        return after["id"]


def read_table(db, model, key_columns):
    return {
        tuple(row[key] for key in key_columns): dict(row)
        for row in db.execute(select(model.__table__)).mappings()
    }


def add_issue(plan, sheet, col, code, message, *, row):
    plan.issues.append(Issue(row, f"{col}{row}", code, message, sheet))


def sheet_rows(content, sheet, header, plan):
    try:
        rows, epoch = worksheet_rows(content, sheet, optional=True)
    except (
        InvalidWorkbook,
        BadZipFile,
        ParseError,
        KeyError,
        IndexError,
        ValueError,
        OSError,
        RuntimeError,
    ):
        plan.issues.append(Issue(None, None, "workbook", "시트를 읽을 수 없습니다.", sheet))
        return
    if not rows:
        return
    columns = "ABCDEFGHI"[: len(header)]
    headings = rows.pop(1, {})
    valid_header = True
    for col, expected in zip(columns, header, strict=True):
        if headings.get(col, ("", ""))[1] != expected:
            plan.issues.append(
                Issue(1, f"{col}1", "header", f"'{expected}' 열이 필요합니다.", sheet)
            )
            valid_header = False
    if not valid_header:
        return
    if rows:
        plan.row_counts[sheet] = len(rows)
    for number, cells in sorted(rows.items()):
        issue = partial(add_issue, plan, sheet, row=number)
        invalid = [
            col
            for col, (kind, _) in cells.items()
            if col not in columns or kind in ("formula", "e", "b")
        ]
        for col in invalid:
            issue(col, "value_type", "양식에 지정된 열에 값을 직접 입력하세요.")
        if not invalid:
            yield {col: cells.get(col, ("", "")) for col in columns}, epoch, issue


def parse_time(cell):
    kind, value = cell
    if kind == "n":
        seconds = round(Decimal(value) * 86400)
        if not 0 <= seconds < 86400 or seconds % 60:
            raise ValueError
        return time(seconds // 3600, seconds // 60 % 60)
    parsed = time.fromisoformat(value)
    if len(value) != 5 or parsed.tzinfo:
        raise ValueError
    return parsed


def stage_references(db, content, plan, max_period, term_code, *, source=WriteSource.web):
    terms = read_table(db, Term, ("code",))
    sets = read_table(db, PeriodSet, ("term_id", "name"))
    periods = read_table(db, Period, ("period_set_id", "number"))
    subjects = read_table(db, Subject, ("name",))
    rooms = read_table(db, Room, ("name",))
    roster = read_table(db, Roster, ("email",))
    teachers = read_table(db, Teacher, ("id",))
    groups = read_table(db, Group, ("code",))
    for child, parent in db.execute(select(GroupParent.group_id, GroupParent.parent_group_id)):
        plan.parents[child].add(parent)

    staged_groups = []
    workbook_terms = set()
    for sheet, headings in HEADERS.items():
        seen = set()
        for cells, epoch, issue in sheet_rows(content, sheet, headings, plan):
            values = [value for _, value in cells.values()]
            if not values[0]:
                issue("A", "required", "첫 번째 열에 기준값이 필요합니다.")
                continue
            try:
                if sheet == "학기":
                    code, _, _ = values
                    dates = []
                    for col in ("B", "C"):
                        try:
                            kind, value = cells[col]
                            dates.append(parse_date(value, kind, epoch))
                        except (ValueError, OverflowError):
                            issue(col, "date", "YYYY-MM-DD 날짜가 필요합니다.")
                    if len(dates) != 2:
                        continue
                    start, end = dates
                    if start > end:
                        issue("C", "date_range", "종료일은 시작일 이후여야 합니다.")
                        continue
                    model, existing, key = Term, terms, (code,)
                    fields = dict(code=code, start_date=start, end_date=end)
                    workbook_terms.add(code)
                elif sheet == "교시":
                    name, number, _, _ = values
                    target = term_code or (
                        next(iter(workbook_terms)) if len(workbook_terms) == 1 else None
                    )
                    if target is None and len(terms) == 1:
                        target = next(iter(terms))[0]
                    if (target,) not in terms:
                        issue("A", "term", "교시가 속할 학기코드를 요청에 지정하세요.")
                        continue
                    if name not in ("기본", "단축", "시험"):
                        issue("A", "period_set", "기본·단축·시험 중 하나를 입력하세요.")
                        continue
                    if not number.isdecimal() or not (
                        1 <= int(number) <= max_period or int(number) in AFTERSCHOOL_PERIODS
                    ):
                        issue("B", "period", f"1~{LAST_PERIOD} 중 교시 번호가 필요합니다.")
                        continue
                    times = []
                    for col in ("C", "D"):
                        try:
                            times.append(parse_time(cells[col]))
                        except (ValueError, OverflowError, InvalidOperation):
                            issue(col, "time", "HH:MM 시간이 필요합니다.")
                    if len(times) != 2:
                        continue
                    start, end = times
                    if start >= end:
                        issue("D", "time_range", "종료 시간은 시작 시간보다 늦어야 합니다.")
                        continue
                    term_id = terms[(target,)]["id"]
                    set_id = plan.upsert(
                        PeriodSet.__table__, sets, (term_id, name), term_id=term_id, name=name
                    )
                    model, existing, key = Period, periods, (set_id, int(number))
                    fields = dict(
                        period_set_id=set_id, number=int(number), start_time=start, end_time=end
                    )
                elif sheet in ("교실", "과목"):
                    name = values[0]
                    model, existing = (Room, rooms) if sheet == "교실" else (Subject, subjects)
                    key, fields = (name,), dict(name=name)
                elif sheet == "교사":
                    name, email, kind, raw_subjects = values
                    email = email.casefold()
                    if (
                        email.count("@") != 1
                        or not all(email.split("@"))
                        or any(c.isspace() for c in email)
                    ):
                        issue("B", "email", "올바른 이메일이 필요합니다.")
                        continue
                    if kind not in ("교사", "직원"):
                        issue("C", "kind", "교사 또는 직원을 입력하세요.")
                        continue
                    if email in seen:
                        issue("B", "duplicate", "중복된 교직원 이메일입니다.")
                        continue
                    seen.add(email)
                    roster_id = plan.upsert(
                        Roster.__table__,
                        roster,
                        (email,),
                        email=email,
                        name=name,
                        kind=RosterKind.teacher if kind == "교사" else RosterKind.staff,
                    )
                    if kind == "교사":
                        linked = [key for key, t in teachers.items() if t["roster_id"] == roster_id]
                        if not linked:
                            linked = [
                                key
                                for key, t in teachers.items()
                                if t["roster_id"] is None and t["name"] == name
                            ]
                        if len(linked) > 1:
                            issue("B", "teacher_identity", "기존 교사 명단의 연결을 확인하세요.")
                            continue
                        key = linked[0] if linked else ("roster", roster_id)
                        plan.upsert(
                            Teacher.__table__,
                            teachers,
                            key,
                            name=name,
                            roster_id=roster_id,
                            subjects=[
                                item.strip() for item in raw_subjects.split(",") if item.strip()
                            ],
                        )
                    continue
                else:
                    code, kind, grade, name, room, parents = values
                    if kind not in GROUP_TYPES:
                        issue("B", "group_type", "반·전공·선택 중 하나를 입력하세요.")
                        continue
                    if groups.get((code,), {}).get("type") == GroupType.afterschool:
                        issue("A", "afterschool", "방과후 강좌로 쓰고 있는 이름입니다.")
                        continue
                    if grade not in ("1", "2", "3"):
                        issue("C", "grade", "학년은 1~3이어야 합니다.")
                        continue
                    if not name:
                        issue("D", "required", "그룹 이름이 필요합니다.")
                        continue
                    if room and (room,) not in rooms:
                        issue("E", "room", "등록된 교실이 필요합니다.")
                        continue
                    if kind == "반" and parents:
                        issue("F", "parent", "소속반은 분반 또는 이동수업에만 지정할 수 있습니다.")
                        continue
                    model, existing, key = Group, groups, (code,)
                    fields = dict(
                        code=code,
                        type=GROUP_TYPES[kind],
                        grade=int(grade),
                        name=name,
                        home_room_id=rooms[(room,)]["id"] if room else None,
                    )
                if key in seen:
                    issue("A", "duplicate", "같은 기준 데이터가 중복되었습니다.")
                    continue
                seen.add(key)
                new_id = plan.upsert(model.__table__, existing, key, **fields)
                if sheet == "그룹":
                    staged_groups.append((new_id, parents, issue))
            except (ValueError, OverflowError):
                issue("A", "value", "셀 값을 확인하세요.")

    for child, raw_parents, issue in staged_groups:
        parent_codes = {code.strip() for code in raw_parents.split(",") if code.strip()}
        missing = {
            code for code in parent_codes if groups.get((code,), {}).get("type") != GroupType.class_
        }
        if missing:
            issue("F", "parent", "등록된 학급만 소속반으로 지정할 수 있습니다.")
            continue
        parent_ids = {groups[(code,)]["id"] for code in parent_codes}
        if parent_ids != plan.parents[child]:
            plan.parent_updates[child] = parent_ids
            plan.parents[child] = parent_ids

    periods_by_set = defaultdict(set)
    for set_id, number in periods:
        periods_by_set[set_id].add(number)
    teacher_ids = defaultdict(list)
    for teacher in teachers.values():
        key = f"T{teacher['id']}" if source == WriteSource.mcp else teacher["name"]
        teacher_ids[key].append(teacher["id"])
    references = References(
        terms={
            code: TermReference(
                t["id"],
                t["start_date"],
                t["end_date"],
                frozenset(periods_by_set[sets.get((t["id"], "기본"), {}).get("id")]),
            )
            for (code,), t in terms.items()
        },
        classes={
            code: ClassGroup(g["id"], g["home_room_id"])
            for (code,), g in groups.items()
            if g["type"] == GroupType.class_
        },
        subjects={name: value["id"] for (name,), value in subjects.items()},
        teachers={name: ids[0] for name, ids in teacher_ids.items() if len(ids) == 1},
        ambiguous_teachers=frozenset(name for name, ids in teacher_ids.items() if len(ids) > 1),
        rooms={name: value["id"] for (name,), value in rooms.items()},
    )
    stage_courses(content, plan, references, subjects, groups)
    return references


def stage_courses(content, plan, references, subjects, groups):
    """방과후 시트. 강좌명으로 과목과 그룹을 함께 등록하고 한 행을 두 교시로 펼친다."""
    spans, grades, occupied = {}, {}, defaultdict(list)
    for cells, epoch, issue in sheet_rows(content, AFTERSCHOOL_SHEET, AFTERSCHOOL_HEADERS, plan):
        term_code, _, _, name, grade, day, time_name, teachers, room = (
            value for _, value in cells.values()
        )
        before = len(plan.issues)
        term = references.terms.get(term_code)
        if term is None:
            issue("A", "term", "등록된 학기코드가 필요합니다.")
        dates = []
        for col in ("B", "C"):
            kind, value = cells[col]
            try:
                dates.append(parse_date(value, kind, epoch))
            except (ValueError, OverflowError):
                issue(col, "date", "YYYY-MM-DD 날짜가 필요합니다.")
                continue
            if term and not term.start <= dates[-1] <= term.end:
                issue(col, "term_date", "강좌 기간은 학기 안에 있어야 합니다.")
        if len(dates) == 2 and dates[0] > dates[1]:
            issue("C", "date_range", "종료일은 시작일 이후여야 합니다.")
        if not name or len(name) > 60:
            issue("D", "course", "강좌명을 60자 안으로 입력하세요.")
        elif groups.get((name,), {}).get("type", GroupType.afterschool) != GroupType.afterschool:
            issue("D", "course", "반이나 분반 코드로 쓰고 있는 이름입니다.")
        if grade not in GRADES:
            issue("E", "grade", "1, 2, 3 또는 전체를 입력하세요.")
        if day not in DAYS:
            issue("F", "weekday", "요일은 월~금만 허용합니다.")
        block = BLOCK_NAMES.get(time_name)
        if block is None:
            issue("G", "block", "방과후1 또는 방과후2를 입력하세요.")
        elif term and not term.periods.issuperset(AFTERSCHOOL_BLOCKS[block]):
            issue("G", "term_period", f"학기 기본 교시표에 {time_name} 시각이 없습니다.")
        names = [t.strip() for t in teachers.split(",")] if teachers else []
        if references.ambiguous_teachers.intersection(names):
            issue("H", "ambiguous_teacher", "동명이인이 있어 담당 교사를 구분할 수 없습니다.")
        elif any(t not in references.teachers for t in names):
            issue("H", "teacher", "등록된 교사 이름을 입력하세요.")
        elif len(names) != len(set(names)):
            issue("H", "duplicate_teacher", "한 칸에 동일한 교사를 중복 지정할 수 없습니다.")
        if room and room not in references.rooms:
            issue("I", "room", "등록된 교실을 입력하세요.")
        if len(plan.issues) > before:
            continue

        start, end = dates
        if spans.setdefault((term.id, name), (start, end)) != (start, end):
            issue("B", "multiple_dates", "한 강좌의 기간은 모든 행이 같아야 합니다.")
        if grades.setdefault(name, GRADES[grade]) != GRADES[grade]:
            issue("E", "grade", "한 강좌의 대상학년은 모든 행이 같아야 합니다.")
        teacher_ids = tuple(references.teachers[t] for t in names)
        room_id = references.rooms.get(room)
        for col, resource in (
            ("D", name),
            *(("H", t) for t in teacher_ids),
            *([("I", room_id)] if room_id is not None else []),
        ):
            taken = occupied[term.id, day, block, col, resource]
            clash = next((row for row, a, b in taken if a <= end and start <= b), None)
            if clash is not None:
                issue(col, "overlap", f"{clash}행 강좌와 겹칩니다.")
            taken.append((issue.keywords["row"], start, end))
        if len(plan.issues) > before:
            continue

        subject_id = plan.upsert(Subject.__table__, subjects, (name,), name=name)
        group_id = plan.upsert(
            Group.__table__,
            groups,
            (name,),
            code=name,
            type=GroupType.afterschool,
            grade=GRADES[grade],
            name=name,
            home_room_id=None,
        )
        plan.courses += [
            Slot(
                issue.keywords["row"],
                term.id,
                start,
                DAYS[day],
                period,
                group_id,
                subject_id,
                teacher_ids,
                room_id,
                effective_to=end,
            )
            for period in AFTERSCHOOL_BLOCKS[block]
        ]


def check_existing_courses(db: Session, plan: ImportPlan) -> None:
    """이번에 바뀌지 않고 남는 강좌와 교사·교실이 겹치는지."""
    replaced = {(s.term_id, s.group_id): (s.effective_from, s.effective_to) for s in plan.courses}
    if not replaced:
        return
    teachers = defaultdict(set)
    old_slots = db.scalars(
        select(BaseSlot).where(
            BaseSlot.term_id.in_({term for term, _ in replaced}),
            BaseSlot.period_number.in_(AFTERSCHOOL_PERIODS),
        )
    ).all()
    ids = [old.id for old in old_slots]
    groups = dict(
        db.execute(
            select(SlotGroup.slot_id, SlotGroup.group_id).where(SlotGroup.slot_id.in_(ids))
        ).all()
    )
    for slot_id, teacher_id in db.execute(
        select(SlotTeacher.slot_id, SlotTeacher.teacher_id).where(SlotTeacher.slot_id.in_(ids))
    ):
        teachers[slot_id].add(teacher_id)
    by_cell = defaultdict(list)
    for old in old_slots:
        by_cell[old.term_id, old.weekday, old.period_number].append(old)

    seen = set()
    for slot in plan.courses:
        for old in by_cell[slot.term_id, slot.weekday, slot.period_number]:
            start, end = old.effective_from, old.effective_to
            span = replaced.get((slot.term_id, groups[old.id]))
            if span and start <= span[1] and (end is None or span[0] <= end):
                # 새 기간과 겹치는 옛 시간은 새 시작일 전날까지만 남는다
                end = span[0] - timedelta(days=1)
            if start > slot.effective_to or (end is not None and end < slot.effective_from):
                continue
            hits = [("H", bool(teachers[old.id].intersection(slot.teacher_ids)))]
            hits.append(("I", slot.room_id is not None and slot.room_id == old.room_id))
            for column, hit in hits:
                if hit and (slot.row, column) not in seen:
                    seen.add((slot.row, column))
                    plan.issues.append(
                        Issue(
                            slot.row,
                            f"{column}{slot.row}",
                            "existing_overlap",
                            "교체 후에도 기존 강좌와 겹칩니다.",
                            AFTERSCHOOL_SHEET,
                        )
                    )


def check_existing(db: Session, plan: ImportPlan) -> None:
    cutovers = {(slot.term_id, slot.group_id): slot.effective_from for slot in plan.slots}
    if not cutovers:
        return
    terms = {term_id for term_id, _ in cutovers if term_id > 0}
    old_slots = db.scalars(select(BaseSlot).where(BaseSlot.term_id.in_(terms))).all()
    old_ids = [slot.id for slot in old_slots]
    groups = defaultdict(set)
    teachers = defaultdict(set)
    for model, field, index in (
        (SlotGroup, SlotGroup.group_id, groups),
        (SlotTeacher, SlotTeacher.teacher_id, teachers),
    ):
        for slot_id, value in db.execute(
            select(model.slot_id, field).where(model.slot_id.in_(old_ids))
        ):
            index[slot_id].add(value)
    home_rooms = dict(db.execute(select(Group.id, Group.home_room_id)).all())
    for operation in plan.writes:
        if operation.table is Group.__table__:
            home_rooms[operation.after["id"]] = operation.after["home_room_id"]
    old_by_cell = defaultdict(list)
    for old in old_slots:
        old_by_cell[(old.term_id, old.weekday, old.period_number)].append(old)

    for slot in plan.slots:
        if any(
            slot.group_id in groups[old.id]
            and len(groups[old.id]) > 1
            and (old.effective_to is None or old.effective_to >= slot.effective_from)
            for old in old_slots
            if old.term_id == slot.term_id
        ):
            plan.issues.append(
                Issue(slot.row, f"E{slot.row}", "shared_slot", "기존 합반 수업을 먼저 정리하세요.")
            )
        collisions = set()
        for old in old_by_cell[(slot.term_id, slot.weekday, slot.period_number)]:
            old_groups = groups[old.id]
            if old.effective_to is not None and old.effective_to < slot.effective_from:
                continue
            if len(old_groups) == 1:
                cutoff = cutovers.get((slot.term_id, next(iter(old_groups))))
                if cutoff is not None and cutoff <= slot.effective_from:
                    continue
                if cutoff is not None and old.effective_from >= cutoff:
                    continue
            if slot.group_id in old_groups or any(
                slot.group_id in plan.parents[g] for g in old_groups
            ):
                collisions.add("E")
            if set(slot.teacher_ids) & teachers[old.id]:
                collisions.add("G")
            old_rooms = {old.room_id} if old.room_id else {home_rooms.get(g) for g in old_groups}
            if slot.room_id is not None and slot.room_id in old_rooms:
                collisions.add("H")
        for column in sorted(collisions):
            plan.issues.append(
                Issue(
                    slot.row,
                    f"{column}{slot.row}",
                    "existing_overlap",
                    "교체 후에도 기존 시간표와 겹칩니다.",
                )
            )


def check_group_changes(db: Session, plan: ImportPlan) -> None:
    home_changes = {
        op.after["id"]: op.after["home_room_id"]
        for op in plan.writes
        if op.table is Group.__table__
        and op.before is not None
        and op.before["home_room_id"] != op.after["home_room_id"]
    }
    affected = set(plan.parent_updates) | home_changes.keys()
    if not affected:
        return

    old_parents = defaultdict(set)
    for child, parent in db.execute(select(GroupParent.group_id, GroupParent.parent_group_id)):
        old_parents[child].add(parent)
    home_rooms = dict(db.execute(select(Group.id, Group.home_room_id)).all())
    cutoffs = {(slot.term_id, slot.group_id): slot.effective_from for slot in plan.slots}
    by_cell = defaultdict(list)
    slots = db.execute(
        select(BaseSlot, SlotGroup.group_id, Term.end_date)
        .join(SlotGroup, SlotGroup.slot_id == BaseSlot.id)
        .join(Term, Term.id == BaseSlot.term_id)
    )
    for slot, group, term_end in slots:
        end = min(slot.effective_to or term_end, term_end)
        cutoff = cutoffs.get((slot.term_id, group))
        if cutoff is not None:
            if cutoff <= slot.effective_from:
                continue
            end = min(end, cutoff - timedelta(days=1))
        by_cell[slot.term_id, slot.weekday, slot.period_number].append((slot, group, end))

    for entries in by_cell.values():
        for left, group, end in entries:
            if group not in affected:
                continue
            for right, other, other_end in entries:
                if left.id == right.id or max(left.effective_from, right.effective_from) > min(
                    end, other_end
                ):
                    continue
                if (
                    (other in plan.parents[group] or group in plan.parents[other])
                    and other not in old_parents[group]
                    and group not in old_parents[other]
                ):
                    plan.issues.append(
                        Issue(
                            None,
                            None,
                            "group_overlap",
                            "소속반 변경 후 기존 수업이 겹칩니다.",
                            "그룹",
                        )
                    )
                    return
                old_room = left.room_id or home_rooms.get(group)
                room = left.room_id or home_changes.get(group, old_room)
                other_old_room = right.room_id or home_rooms.get(other)
                other_room = right.room_id or home_changes.get(other, other_old_room)
                if room is not None and room == other_room and old_room != other_old_room:
                    plan.issues.append(
                        Issue(
                            None,
                            None,
                            "room_overlap",
                            "홈교실 변경 후 기존 수업이 겹칩니다.",
                            "그룹",
                        )
                    )
                    return


def upload_revision(db: Session, content: bytes, term_code: str | None) -> str:
    digest = sha256(content)
    digest.update(json.dumps(term_code).encode())
    for model in (
        BaseSlot,
        SlotGroup,
        SlotTeacher,
        Term,
        Period,
        PeriodSet,
        Group,
        GroupParent,
        Room,
        Roster,
        Subject,
        Teacher,
    ):
        table = model.__table__
        digest.update(table.name.encode())
        for row in db.execute(select(table).order_by(*table.primary_key.columns)):
            digest.update(json.dumps(tuple(row), default=str, ensure_ascii=False).encode())
    return digest.hexdigest()


class StalePreview(Exception):
    pass


def preview_upload(
    db: Session,
    content: bytes,
    max_period: int,
    term_code: str | None,
    *,
    source: WriteSource = WriteSource.web,
):
    revision = upload_revision(db, content, term_code) if len(content) <= MAX_FILE_BYTES else None
    plan = plan_upload(db, BytesIO(content), max_period, term_code, source=source)
    return plan.issues, revision if not plan.issues else None


def plan_upload(
    db: Session,
    upload: BinaryIO,
    max_period: int,
    term_code: str | None,
    *,
    source: WriteSource = WriteSource.web,
) -> ImportPlan:
    plan = ImportPlan()
    content = upload.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        plan.issues.append(Issue(None, None, "file_size", "XLSX는 최대 5 MiB입니다."))
        return plan
    try:
        base_rows, epoch = worksheet_rows(content, optional=True)
    except (
        InvalidWorkbook,
        BadZipFile,
        ParseError,
        KeyError,
        IndexError,
        OSError,
        RuntimeError,
        ValueError,
    ):
        plan.issues.append(Issue(None, None, "xlsx", "XLSX 파일을 읽을 수 없습니다."))
        return plan
    codes = {cells.get("A", ("", ""))[1] for row, cells in base_rows.items() if row > 1}
    if term_code is None and len(codes - {""}) == 1:
        term_code = next(iter(codes - {""}))
    references = stage_references(db, content, plan, max_period, term_code, source=source)
    if any(row > 1 for row in base_rows):
        plan.row_counts[SHEET] = len(base_rows) - int(1 in base_rows)
        validation = validate_slot_rows(base_rows, epoch, references, max_period=max_period)
        plan.issues.extend(validation.errors)
        plan.slots = validation.slots
        check_existing(db, plan)
    check_existing_courses(db, plan)
    if not plan.issues:
        check_group_changes(db, plan)
    if not plan.issues and not plan.row_counts:
        plan.issues.append(Issue(None, None, "empty", "처리할 시간표 또는 기준 데이터가 없습니다."))
    return plan


def audit(db, batch, entity, entity_id, before, after):
    def snapshot(values):
        return {
            key: value.isoformat() if hasattr(value, "isoformat") else value
            for key, value in values.items()
        }

    db.add(
        ChangeLog(
            batch_id=batch.id,
            entity=entity,
            entity_id=entity_id,
            action="create" if before is None else "update",
            before=snapshot(before) if before is not None else None,
            after=snapshot(after),
            user_id=batch.user_id,
            source=batch.source,
        )
    )


def apply_plan(db: Session, plan: ImportPlan, batch: ImportBatch) -> None:
    connection = db.connection()
    real_ids = {}

    def resolve(id):
        return real_ids.get(id, id)

    for operation in plan.writes:
        table, before, after = operation.table, operation.before, operation.after
        values = {
            key: resolve(value) if key.endswith("_id") else value
            for key, value in after.items()
            if key != "id"
        }
        if before is None:
            id = connection.execute(
                insert(table).values(**values).returning(table.c.id)
            ).scalar_one()
            real_ids[after["id"]] = id
        else:
            id = resolve(before["id"])
            connection.execute(update(table).where(table.c.id == id).values(**values))
        audit(db, batch, table.name, id, before, {"id": id, **values})

    parent = GroupParent.__table__
    for child, desired in plan.parent_updates.items():
        child_id = resolve(child)
        before = sorted(
            connection.scalars(
                select(parent.c.parent_group_id).where(parent.c.group_id == child_id)
            )
        )
        after = sorted(resolve(value) for value in desired)
        connection.execute(delete(parent).where(parent.c.group_id == child_id))
        if after:
            connection.execute(
                insert(parent),
                [{"group_id": child_id, "parent_group_id": parent_id} for parent_id in after],
            )
        audit(
            db,
            batch,
            parent.name,
            child_id,
            {"parent_group_ids": before},
            {"parent_group_ids": after},
        )

    slots = [
        replace(
            slot,
            term_id=resolve(slot.term_id),
            group_id=resolve(slot.group_id),
            teacher_ids=tuple(resolve(id) for id in slot.teacher_ids),
            room_id=resolve(slot.room_id),
            subject_id=resolve(slot.subject_id),
        )
        for slot in (*plan.slots, *plan.courses)
    ]
    for slot in {(s.term_id, s.group_id): s for s in slots}.values():
        replace_class_schedule(
            connection, TABLES, slot, user_id=batch.user_id, source=batch.source, batch_id=batch.id
        )
    for slot in slots:
        insert_slot(
            connection, TABLES, slot, user_id=batch.user_id, source=batch.source, batch_id=batch.id
        )


def lock_tables(db: Session) -> None:
    """업로드가 고치는 표를 다른 쓰기로부터 잠근다. 읽기는 막지 않는다."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text(
                "LOCK TABLE base_slots, groups, group_parents, period_sets, periods, rooms, "
                "rosters, slot_groups, slot_teachers, subjects, teachers, terms "
                "IN SHARE ROW EXCLUSIVE MODE"
            )
        )


def commit_upload(
    db: Session,
    upload: BinaryIO,
    *,
    user_id: int,
    max_period: int,
    term_code: str | None,
    preview_revision: str,
    source: WriteSource = WriteSource.web,
    token_id: int | None = None,
):
    content = upload.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise ImportConflicts((Issue(None, None, "file_size", "XLSX는 최대 5 MiB입니다."),))
    with db.begin():
        require_writable(db)
        lock_tables(db)
        if upload_revision(db, content, term_code) != preview_revision:
            raise StalePreview
        plan = plan_upload(db, BytesIO(content), max_period, term_code, source=source)
        if plan.issues:
            raise ImportConflicts(tuple(plan.issues))
        if source == WriteSource.mcp:
            # Same locking order as role changes: owner first, then token.
            # Recheck after waiting for the import lock and validating the workbook.
            db.execute(select(User.id).where(User.id == user_id).with_for_update(read=True))
            token = db.scalar(
                select(ApiToken)
                .where(
                    ApiToken.id == token_id,
                    ApiToken.user_id == user_id,
                    ApiToken.scope == "import",
                    ApiToken.revoked_at.is_(None),
                )
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
            if not token or token.expires_at <= datetime.now(UTC):
                raise PermissionError
        batch = ImportBatch(
            user_id=user_id,
            source=source,
            sheets=list(plan.row_counts),
            row_counts=plan.row_counts,
        )
        db.add(batch)
        db.flush()
        apply_plan(db, plan, batch)
        batch.committed_at = datetime.now(UTC)
        return batch.id, plan.row_counts
