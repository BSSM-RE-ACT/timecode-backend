"""AI 도우미 — 말로 적은 변경을 초안으로 바꾸고, 저장된 변경으로 안내문을 쓴다.

모델은 문장의 종류와 '어디가 날짜이고 어디가 이름인지'만 알려 준다. 이름·수업은 모두 DB에서 찾고,
못 찾거나 여럿이면 되묻는다. 여기서는 아무것도 저장하지 않는다.
"""

import datetime as dt
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.exact import Vocabulary, confirm, leftovers
from app.ai.model import MAX_CHARS, Parsed, Span, sentence_tagger
from app.ai.values import (
    WEEKDAYS,
    GroupRef,
    key,
    parse_dates,
    parse_groups,
    parse_periods,
    week_word,
)
from app.core.config import get_settings
from app.models.tables import ChangeScope, ChangeType, Group, GroupType, Room, Subject, Teacher
from app.schemas.assistant import (
    AssistantDraft,
    AssistantDrafts,
    DraftChange,
    DraftItem,
    DraftSwap,
    NoticeRead,
    Understood,
)
from app.schemas.change import CellSwap, ChangeCreate, CheckedCellRef
from app.schemas.free import FreeTeacher
from app.services import recommend
from app.services.common import InvalidError
from app.services.free import free_teachers
from app.services.overlay import Cell, CellStatus
from app.services.schedule import Schedule, load_schedule
from app.services.timetable_read import mask_teacher

MAX_CHANGES = 50  # ChangeBatch와 같다
MAX_LINES = 40
MIN_CONFIDENCE = 0.5
LABELS = {
    "DATE": "날짜",
    "PERIOD": "교시",
    "GROUP": "학급",
    "SUBJECT": "과목",
    "TEACHER": "교사",
    "NEW": "대신할 교사",
    "ROOM": "교실",
    "REASON": "사유",
}
# 교사가 자리를 비운다는 말. 이 말이 있으면 행사가 아니라 그 교사의 수업을 채워야 한다
_AWAY = re.compile(r"출장|연수|병가|연가|공가|휴가|조퇴|결근|외출|병원|예비군")
HELP = "보강·휴강·교실 변경·교체·행사를 적어 주세요. 예: 내일 3교시 김민준 선생님 출장"


def day_name(day: dt.date) -> str:
    return f"{day.month}/{day.day}({WEEKDAYS[day.weekday()]})"


def period_name(periods: Iterable[int]) -> str:
    """[1, 2, 3, 5] → '1~3, 5교시'"""
    runs: list[list[int]] = []
    for n in sorted(periods):
        if runs and runs[-1][-1] == n - 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    return ", ".join(f"{r[0]}~{r[-1]}" if len(r) > 1 else f"{r[0]}" for r in runs) + "교시"


@dataclass
class Names:
    """이름 대조에 쓰는 기준 데이터"""

    groups: dict[int, Group]
    subjects: dict[int, str]
    teachers: dict[int, str]
    rooms: dict[int, str]

    @classmethod
    def load(cls, db: Session) -> "Names":
        return cls(
            groups={g.id: g for g in db.scalars(select(Group).order_by(Group.code))},
            subjects={i: n for i, n in db.execute(select(Subject.id, Subject.name))},
            teachers={i: n for i, n in db.execute(select(Teacher.id, Teacher.name))},
            rooms={i: n for i, n in db.execute(select(Room.id, Room.name))},
        )

    @property
    def classes(self) -> list[Group]:
        return [g for g in self.groups.values() if g.type == GroupType.class_]

    def vocabulary(self, teachers: bool = True) -> Vocabulary:
        return Vocabulary(
            subjects=self.subjects.values(),
            rooms=self.rooms.values(),
            teachers=self.teachers.values() if teachers else (),
            is_group=lambda text: any(self.find_groups(ref) for ref in parse_groups(text)),
        )

    def find_teachers(self, text: str) -> list[int]:
        """전체 이름 → 성이나 이름만 → 포함하는 이름 순으로 처음 걸리는 것들"""
        text = key(text)
        if not text:
            return []
        for match in (
            lambda name: name == text,
            lambda name: name.startswith(text) if len(text) == 1 else name[1:] == text,
            lambda name: len(text) > 1 and text in name,
        ):
            if found := [i for i, name in self.teachers.items() if match(key(name))]:
                return found
        return []

    def find_groups(self, ref: GroupRef) -> list[int]:
        found = [g for g in self.classes if ref.grade in (None, g.grade)]
        if ref.number is None:
            return [g.id for g in found]
        code = f"{ref.grade}-{ref.number}"
        named = {key(code), key(f"{ref.grade}학년 {ref.number}반")}
        return [g.id for g in found if g.code == code or key(g.name) in named]


def find_by_name(names: dict[int, str], text: str) -> list[int]:
    """과목·교실: 같은 이름 → 포함하는 이름"""
    text = key(text)
    same = [i for i, name in names.items() if key(name) == text]
    return same or [i for i, name in names.items() if len(text) > 1 and text in key(name)]


@dataclass
class Draft:
    """초안을 만드는 동안 모으는 값"""

    db: Session
    names: Names
    today: dt.date
    max_period: int
    dates: list[dt.date] = field(default_factory=list)
    periods: list[int] = field(default_factory=list)
    groups: list[int] = field(default_factory=list)
    whole_school: bool = False
    subjects: list[int] = field(default_factory=list)
    teacher: int | None = None
    new_teacher: int | None = None
    room: int | None = None
    memo: str | None = None
    moments: list[tuple[dt.date | None, int]] = field(default_factory=list)  # 교체용: 말한 순서
    understood: list[Understood] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    changes: list[DraftChange] = field(default_factory=list)
    swap: DraftSwap | None = None
    schedules: dict[dt.date, Schedule] = field(default_factory=dict)

    # ---------- 1단계: 찾은 말을 값으로 ----------
    def read(self, spans: Iterable[Span]) -> None:
        for span in spans:
            value = getattr(self, f"_read_{span.label.lower()}")(span.text)
            self.understood.append(
                Understood(label=LABELS[span.label], text=span.text, value=value)
            )
        self.dates = sorted(set(self.dates))
        self.periods = sorted(set(self.periods))
        self.groups = list(dict.fromkeys(self.groups))

    def _read_date(self, text: str) -> str | None:
        # '다음 주 월요일이랑 수요일'의 수요일도 다음 주다
        week = week_word(text)
        if not week and self._week and re.match(rf"[{WEEKDAYS}](?:요일|욜|$)", text):
            text = f"{self._week} {text}"
        self._week = week or self._week
        found = parse_dates(text, self.today)
        if not found:
            self.questions.append(f"'{text}'이(가) 며칠인지 모르겠어요. 12/28처럼 적어 주세요.")
            return None
        if why := self._unsure(text, found[0]):
            self.questions.append(why)
            return None
        self.dates += found
        # 날짜를 뒤에 말했으면(3교시 내일) 앞의 교시도 이 날짜로 본다
        self.moments = [(d or found[0], p) for d, p in self.moments]
        self._last_date = found[0]
        return day_name(found[0]) + (f"~{day_name(found[-1])}" if len(found) > 1 else "")

    def _unsure(self, text: str, day: dt.date) -> str | None:
        """'12/28(화)'인데 월요일이거나, 17일에 '16일'이라고 해서 어제인지 다음 달인지 모를 때"""
        said = re.match(rf"[^(~∼–]*\d\s*일?\s*\(?([{WEEKDAYS}])(?:요일|\))", text)
        if said and said[1] != WEEKDAYS[day.weekday()]:
            return f"'{text}'의 날짜와 요일이 달라요. {day_name(day)}인가요?"
        if re.match(r"\d{1,2}일", text) and 0 < self.today.day - day.day <= 14:
            return f"'{text}'이(가) 몇 월인지 모르겠어요. {day.month}/{day.day}처럼 적어 주세요."
        return None

    _last_date: dt.date | None = None
    _week: str | None = None

    def _read_period(self, text: str) -> str | None:
        found = parse_periods(text, self.max_period)
        if not found:
            self.questions.append(f"'{text}'을(를) 1~{self.max_period}교시로 읽지 못했어요.")
            return None
        self.periods += found
        self.moments += [(self._last_date, p) for p in found]
        return period_name(found)

    def _read_group(self, text: str) -> str | None:
        refs = parse_groups(text)
        found = [g for ref in refs for g in self.names.find_groups(ref)]
        if not found:
            self.questions.append(f"'{text}' 학급을 찾지 못했어요.")
            return None
        self.whole_school |= refs == [GroupRef()]
        self.groups += found
        if self.whole_school:
            return "전교"
        if len(refs) == 1 and refs[0].number is None:
            return f"{refs[0].grade}학년 전체"
        return ", ".join(self.names.groups[g].name for g in found)

    def _read_subject(self, text: str) -> str | None:
        found = find_by_name(self.names.subjects, text)
        if not found:
            self.notes.append(f"'{text}' 과목은 등록된 과목에 없어서 빼고 찾았어요.")
            return None
        self.subjects += found
        return ", ".join(self.names.subjects[i] for i in found)

    def _one_teacher(self, text: str) -> int | None:
        found = self.names.find_teachers(text)
        if len(found) == 1:
            return found[0]
        if not found:
            self.questions.append(f"'{text}' 선생님을 교사 명단에서 찾지 못했어요.")
        else:
            who = ", ".join(sorted(self.names.teachers[i] for i in found)[:8])
            self.questions.append(f"'{text}' 선생님이 여러 명이에요. 어느 분인가요? ({who})")
        return None

    def _read_teacher(self, text: str) -> str | None:
        teacher = self._one_teacher(text)
        if teacher is not None and self.teacher not in (None, teacher):
            self.questions.append("교사가 여러 명이에요. 한 분씩 적어 주세요.")
        self.teacher = teacher or self.teacher
        return self.names.teachers.get(teacher or 0)

    def _read_new(self, text: str) -> str | None:
        teacher = self._one_teacher(text)
        self.new_teacher = teacher or self.new_teacher
        return self.names.teachers.get(teacher or 0)

    def _read_room(self, text: str) -> str | None:
        """'체육관 말고 강당'처럼 둘이면 뒤에 말한 곳"""
        found = find_by_name(self.names.rooms, text)
        self.room = found[0] if len(found) == 1 else None
        if len(found) == 1:
            return self.names.rooms[found[0]]
        self._bad_room = (text, sorted(self.names.rooms[i] for i in found))
        return None

    _bad_room: tuple[str, list[str]] | None = None

    def _read_reason(self, text: str) -> str:
        self.memo = f"{self.memo}, {text}" if self.memo else text
        return text

    # ---------- 2단계: 시간표에서 수업 찾기 ----------
    def schedule(self, day: dt.date) -> Schedule:
        if day not in self.schedules:
            self.schedules[day] = load_schedule(self.db, day, day)
        return self.schedules[day]

    def label(self, day: dt.date, cell: Cell) -> str:
        names = self.names
        teachers = ", ".join(names.teachers.get(t, "?") for t in cell.teacher_ids)
        lesson = names.subjects.get(cell.subject_id or 0, "수업")
        where = f"{day_name(day)} {cell.period_number}교시 {names.groups[cell.group_id].name}"
        return f"{where} {lesson}" + (f" · {teachers}" if teachers else "")

    def school_days(self) -> list[dt.date]:
        days = []
        for day in self.dates:
            if self.schedule(day).is_off(day):
                self.notes.append(f"{day_name(day)}은 공휴일·방학이거나 학기 밖이라 수업이 없어요.")
            else:
                days.append(day)
        return days

    def lessons(self) -> list[tuple[dt.date, Cell]]:
        """말한 조건에 모두 맞는 수업"""
        found = []
        for day in self.school_days():
            s = self.schedule(day)
            found_here = [
                (day, c)
                for c in s.cells(day)
                if c.has_lesson
                and (not self.periods or c.period_number in self.periods)
                and (not self.groups or any(s.in_group(c, g) for g in self.groups))
                and (not self.subjects or c.subject_id in self.subjects)
                and (self.teacher is None or self.teacher in c.teacher_ids)
            ]
            matched = [(d, c) for d, c in found_here if c.period_number <= self.max_period]
            if len(matched) < len(found_here):
                self.notes.append(f"{day_name(day)} 방과후 수업은 방과후 화면에서 바꿔 주세요.")
            if not matched:
                self.notes.append(f"{day_name(day)}에는 조건에 맞는 수업이 없어요.")
            found += matched
        return found

    def add(self, label: str, candidates: list[FreeTeacher] | None = None, **values) -> None:
        change = ChangeCreate(memo=self.memo, **values)
        self.changes.append(DraftChange(label=label, change=change, candidates=candidates or []))

    # ---------- 3단계: 종류별 초안 ----------
    def make_substitute(self) -> None:
        if self.teacher is None and not (self.groups and self.periods):
            self.questions.append("어느 선생님의 수업인지, 또는 몇 교시 어느 학급인지 알려 주세요.")
            return
        # '1교시 1-2 보강 허윤진': 그 수업의 담당이 아닌 교사를 말했으면 대신 들어갈 사람이다
        if self.teacher and not self.new_teacher and self.groups and self.periods:
            teacher, self.teacher = self.teacher, None
            taught = {t for _, cell in self.lessons() for t in cell.teacher_ids}
            self.notes.clear()
            if taught and teacher not in taught:
                self.new_teacher = teacher
                for u in self.understood:
                    u.label = LABELS["NEW"] if u.label == LABELS["TEACHER"] else u.label
            else:
                self.teacher = teacher
        free: dict[tuple[dt.date, int], list[FreeTeacher]] = {}
        covers: dict[dt.date, Counter[int]] = {}
        for day, cell in self.lessons():
            old = self.teacher or (cell.teacher_ids[0] if cell.teacher_ids else None)
            at = (day, cell.period_number)
            if at not in free:
                periods = free_teachers(self.db, day, cell.period_number).periods
                free[at] = periods[0].teachers if periods else []
            candidates = [t for t in free[at] if t.id != old]
            subject = self.names.subjects.get(cell.subject_id or 0, "")
            if day not in covers:
                covers[day] = recommend.recent_covers(self.db, day)
            x = recommend.features(self.schedule(day), day, cell, subject, candidates, covers[day])
            candidates = recommend.order(candidates, x)
            if self.new_teacher and all(t.id != self.new_teacher for t in candidates):
                who = self.names.teachers[self.new_teacher]
                self.notes.append(f"{who} 선생님은 {day_name(day)} {at[1]}교시에 비어 있지 않아요.")
            self.add(
                self.label(day, cell),
                candidates,
                date=day,
                period_number=cell.period_number,
                scope=ChangeScope.group,
                group_id=cell.group_id,
                teacher_id=old,
                new_teacher_id=self.new_teacher,
                type=ChangeType.substitute,
            )

    def make_cancel(self) -> None:
        if self.teacher is not None or self.subjects:
            for day, cell in self.lessons():
                self.add(
                    self.label(day, cell),
                    date=day,
                    period_number=cell.period_number,
                    scope=ChangeScope.group,
                    group_id=cell.group_id,
                    type=ChangeType.cancel,
                )
        elif not self.groups:
            self.questions.append("어느 학급(또는 전교) 수업인지 알려 주세요.")
        else:
            self._cover(ChangeType.cancel)

    def make_event(self) -> None:
        if not self.groups and self.teacher is not None:
            self.questions.append("어느 학급의 행사인지, 전교 행사인지 알려 주세요.")
            return
        if not self.groups:
            self.whole_school = True
            self.notes.append("학급을 안 적어서 전교 행사로 봤어요.")
        self._cover(ChangeType.event)

    def _cover(self, type: ChangeType) -> None:
        """학급·전교 단위로 덮는다. 교시를 안 말하면 종일 한 건."""
        targets = [None] if self.whole_school else self.groups
        for day in self.school_days():
            for period in self.periods or [None]:
                for group in targets:
                    who = self.names.groups[group].name if group else "전교"
                    when = f"{period}교시" if period else "종일"
                    self.add(
                        f"{day_name(day)} {when} {who}",
                        date=day,
                        period_number=period,
                        scope=ChangeScope.group if group else ChangeScope.all,
                        group_id=group,
                        type=type,
                    )

    def make_room(self) -> None:
        if self.room is None:
            text, near = self._bad_room or ("", [])
            hint = f" ({', '.join(near[:8])} 중 어디인가요?)" if near else ""
            self.questions.append(
                f"'{text}' 교실을 찾지 못했어요.{hint}"
                if text
                else "어느 교실로 바꿀지 알려 주세요."
            )
        if self.teacher is None and not self.groups:
            self.questions.append("어느 학급 수업인지 알려 주세요.")
        if self.questions:
            return
        for day, cell in self.lessons():
            self.add(
                f"{self.label(day, cell)} → {self.names.rooms[self.room]}",
                date=day,
                period_number=cell.period_number,
                scope=ChangeScope.group,
                group_id=cell.group_id,
                room_id=self.room,
                type=ChangeType.room,
            )

    def make_swap(self) -> None:
        moments = [(d or self.dates[0], p) for d, p in self.moments]
        if len(self.groups) != 1:
            self.questions.append("교체할 학급 하나를 알려 주세요.")
        if len(moments) != 2 or moments[0] == moments[1]:
            self.questions.append("바꿀 두 시간을 알려 주세요. 예: 월요일 3교시랑 화요일 5교시")
        if self.questions:
            return
        group, labels, refs = self.groups[0], [], []
        for day, period in moments:
            s = self.schedule(day)
            if s.is_off(day):
                self.notes.append(f"{day_name(day)}은 공휴일·방학이거나 학기 밖이라 수업이 없어요.")
                return
            cell = next(
                (c for c in s.cells(day) if (c.period_number, c.group_id) == (period, group)), None
            )
            refs.append(CheckedCellRef(date=day, period_number=period, group_id=group))
            empty = f"{day_name(day)} {period}교시 {self.names.groups[group].name} (빈 시간)"
            labels.append(self.label(day, cell) if cell and cell.has_lesson else empty)
        if labels[0].endswith("(빈 시간)"):
            if labels[1].endswith("(빈 시간)"):
                self.notes.append("두 시간 모두 수업이 없어요.")
                return
            refs.reverse()
            labels.reverse()
        self.swap = DraftSwap(
            source_label=labels[0],
            target_label=labels[1],
            swap=CellSwap(source=refs[0], target=refs[1], memo=self.memo),
        )


def draft_from(
    db: Session,
    parsed: Parsed,
    today: dt.date,
    names: Names | None = None,
    date: Span | None = None,
) -> AssistantDraft:
    """모델이 읽은 결과 → 초안. date는 문장에 날짜가 없을 때 쓸, 위 줄에서 말한 날짜"""
    names = names or Names.load(db)
    parsed = confirm(parsed, names.vocabulary())
    d = Draft(db, names, today, get_settings().max_period)
    intent = parsed.intent or "other"
    labels = {s.label for s in parsed.spans}
    one_teacher = "TEACHER" in labels and "GROUP" not in labels
    if intent == "event" and one_teacher and _AWAY.search(parsed.text):
        intent = "substitute"
    if intent == "other" or parsed.confidence < MIN_CONFIDENCE:
        d.questions.append(HELP)
    else:
        carried = date is not None and all(x.label != "DATE" for x in parsed.spans)
        d.read([date, *parsed.spans] if carried else parsed.spans)
        if carried:
            d.notes.append(f"날짜가 없어서 위에 적힌 '{date.text}'로 봤어요.")
        d.notes += [f"'{word}'은(는) 못 읽었어요. 확인해 주세요." for word in leftovers(parsed)]
        if not d.dates and not any(u.label == "날짜" for u in d.understood):
            d.questions.append("날짜를 알려 주세요. 예: 내일, 12/28, 다음 주 화요일")
        if not d.questions:
            getattr(d, f"make_{intent}")()
        if len(d.changes) > MAX_CHANGES:
            d.questions.append(
                f"한 번에 {MAX_CHANGES}건까지 만들 수 있어요. 날짜나 학급을 나눠 적어 주세요."
            )
            d.changes = []
    return AssistantDraft(
        intent=intent,
        confidence=round(parsed.confidence, 3),
        understood=d.understood,
        questions=d.questions,
        notes=d.notes,
        changes=d.changes,
        swap=d.swap,
    )


# ---------- 여러 건 ----------
_KAKAO = re.compile(r"^\[[^\]]+\]\s*\[(?:오전|오후)\s*[\d:]+\]\s*")
# '2. 6교시'의 2.는 머리표지만 '12. 28. 3교시'의 12.는 날짜다
_NUMBER = r"\d{1,2}\)|\d{1,2}\.\s+(?!\d{1,2}(?:\.|\(|\s+(?!교)|$))"
_BULLET = re.compile(rf"^\s*(?:[-•·*▶●■□★※]+|[①-⑳]|{_NUMBER})\s*")
_SENTENCE = re.compile(r"(?<=[^\d\s][.!?])\s+")
_HEADER = re.compile(r"[\s:·,.\-()\[\]<>~!]|시간표|변경|사항|안내|공지|일정|입니다|날짜")


def split_text(text: str) -> list[str]:
    """붙여넣은 글 → 한 건씩. 머리표와 카카오톡의 '[이름] [오후 3:12]'는 뗀다."""
    parts = []
    for line in map(str.strip, text.splitlines()):
        if not re.fullmatch(r"-{3,}.*-{3,}", line):  # 카카오톡 날짜 구분선
            parts += _SENTENCE.split(_BULLET.sub("", _KAKAO.sub("", line)))
    return [p.strip() for p in parts if p.strip()]


def _is_header(parsed: Parsed) -> bool:
    """'12월 28일(월) 변경사항'처럼 날짜만 있는 줄"""
    if [s.label for s in parsed.spans] != ["DATE"]:
        return False
    [span] = parsed.spans
    return not _HEADER.sub("", parsed.text[: span.start] + parsed.text[span.end :])


def drafts_from(
    db: Session, texts: list[str], today: dt.date, read: Callable[[str], Parsed]
) -> AssistantDrafts:
    """한 건씩 나눈 글 → 초안들. 날짜가 없는 줄은 위 줄의 날짜를 쓴다."""
    names, date = Names.load(db), None
    words = names.vocabulary()
    result = AssistantDrafts(items=[], skipped=[])
    for text in texts:
        if len(text) > MAX_CHARS:
            result.skipped.append(text)
            continue
        parsed = confirm(read(text), words)
        said = [s for s in parsed.spans if s.label == "DATE"]
        if _is_header(parsed) and parse_dates(said[0].text, today):
            date = said[0]
            continue
        # 인사말이나 '보강 부탁드려요'처럼 뜻만 있는 줄은 넘긴다
        about = any(s.label != "REASON" for s in parsed.spans)
        known = parsed.intent not in (None, "other") and parsed.confidence >= MIN_CONFIDENCE
        if len(texts) > 1 and not (about and known):
            result.skipped.append(text)
            continue
        draft = draft_from(db, parsed, today, names, date)
        result.items.append(DraftItem(text=text, draft=draft))
        if said and parse_dates(said[0].text, today):
            date = said[0]
    return result


def drafts(db: Session, text: str, today: dt.date) -> AssistantDrafts:
    texts = split_text(text)
    if len(texts) > MAX_LINES:
        raise InvalidError(f"한 번에 {MAX_LINES}줄까지 읽을 수 있어요. 나눠서 붙여넣어 주세요")
    return drafts_from(db, texts, today, sentence_tagger())


# ---------- 안내문 ----------
def _who(names: Names, groups: set[int]) -> str:
    """전교 > 학년 전체 > 학급 이름"""
    classes: dict[int, set[int]] = defaultdict(set)
    for g in names.classes:
        classes[g.grade].add(g.id)
    if groups >= {g.id for g in names.classes}:
        return "전교"
    parts, left = [], set(groups)
    for grade, members in sorted(classes.items()):
        if len(members) > 1 and members <= left:
            parts.append(f"{grade}학년 전체")
            left -= members
    parts += [names.groups[g].name for g in sorted(left, key=lambda g: names.groups[g].code)]
    return ", ".join(parts)


def notice(db: Session, day: dt.date) -> NoticeRead:
    """그날 저장된 변경으로 안내문을 쓴다. 메모에는 개인 사정이 있을 수 있어 넣지 않는다."""
    s, names = load_schedule(db, day, day), Names.load(db)
    base = s.base(day) if not s.is_off(day) else {}

    def teachers(cell: Cell) -> str:
        return ", ".join(mask_teacher(names.teachers[t]) for t in cell.teacher_ids) or "담당 없음"

    def room(cell: Cell) -> str:
        return names.rooms.get(s.room(cell) or 0, "교실 미정")

    def subject(cell: Cell) -> str:
        return names.subjects.get(cell.subject_id or 0, "수업")

    def body(cell: Cell) -> str | None:
        old = base.get((cell.period_number, cell.group_id))
        if cell.status == CellStatus.event:
            return "행사로 수업이 없습니다."
        if cell.status == CellStatus.cancelled:
            return f"{subject(old or cell)} 휴강입니다."
        if old is None:
            return f"{subject(cell)}({teachers(cell)}) 수업이 추가됩니다."
        parts = []
        if old.subject_id != cell.subject_id:
            parts.append(f"{subject(old)} → {subject(cell)}({teachers(cell)})")
        elif old.teacher_ids != cell.teacher_ids:
            parts.append(f"{subject(cell)} 담당 {teachers(old)} → {teachers(cell)}")
        if s.room(old) != s.room(cell):
            parts.append(
                f"교실 {room(old)} → {room(cell)}"
                if parts
                else f"{subject(cell)} 교실 {room(old)} → {room(cell)}"
            )
        return ", ".join(parts) or None

    lines: dict[tuple[int, str], set[int]] = defaultdict(set)  # (학급, 내용) → 교시들
    count = 0
    for cell in s.cells(day):
        if cell.change_ids and (text := body(cell)):
            lines[cell.group_id, text].add(cell.period_number)
            count += 1
    merged: dict[tuple[tuple[int, ...], str], set[int]] = defaultdict(set)  # → 학급들
    for (group, text), periods in lines.items():
        merged[tuple(sorted(periods)), text].add(group)

    title = f"[시간표 변경 안내] {day.month}월 {day.day}일({WEEKDAYS[day.weekday()]})"
    rows = [
        (periods, f"· {period_name(periods)} {_who(names, groups)}: {text}")
        for (periods, text), groups in merged.items()
    ]
    rows.sort()
    content = [text for _, text in rows] or ["변경된 수업이 없습니다."]
    return NoticeRead(date=day, count=count, text="\n".join([title, "", *content]))
