"""말로 시간표 물어보기.

모델은 어디가 날짜·교시·학급인지만 찾고, 답은 전부 시간표에서 찾은 값으로 만든다.
질문은 어디에도 저장하지 않는다.
"""

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import replace

from sqlalchemy.orm import Session

from app.ai.exact import confirm, unread
from app.ai.model import Parsed, Span, sentence_tagger
from app.ai.values import GroupRef, parse_week
from app.core.config import get_settings
from app.schemas.ask import AskAnswer, AskLesson
from app.services.assistant import LABELS, Draft, Names, day_name, period_name
from app.services.overlay import Cell, CellStatus
from app.services.schedule import days_between, load_schedule
from app.services.timetable_read import mask_teacher

MAX_LESSONS = 60
HELP = "시간표에 대해 물어봐 주세요. 예: 1-2 내일 3교시 뭐야? / 이번 주 바뀐 수업 있어?"
STAFF_ONLY = "선생님 이름으로 찾는 건 교직원 로그인 후에 쓸 수 있어요."
_CHANGED = re.compile(r"바뀐|바뀌|바꼈|변경|변동|달라|휴강|보강|교체")
_WHEN = re.compile(r"언제|며칠|무슨\s*요일|몇\s*교시")
_MINE = re.compile(r"(?:^|\s)(?:내|제|나의|저의)\s*(?:수업|시간표)")
_PERSON = re.compile(
    r"(?<![가-힣])(?!담임|교과|어느|어떤|무슨|우리|담당|보강|누구)([가-힣]{1,4}?)\s*(?:선생님|선생|쌤|샘)"
)
# '음악 선생님 누구야'는 되지만 '음악쌤 내일 수업'은 누구를 말하는지 알 수 없다
_SUBJECT_TEACHER = re.compile(r"([가-힣A-Za-z0-9]+)\s*(?:선생님|선생|쌤|샘)(?!.*누구)")
_TOPIC = re.compile(r"수업|시간표|교시|과목")


class Question(Draft):
    """문장 읽기는 초안과 같고, 한 주 전체와 비로그인만 다르다."""

    staff = False

    def _read_date(self, text: str) -> str | None:
        if week := parse_week(text, self.today):
            self.dates += week
            return f"{day_name(week[0])}~{day_name(week[-1])}"
        return super()._read_date(text)

    def _read_subject(self, text: str) -> str | None:
        found = super()._read_subject(text)
        if found is None:
            self.notes.clear()
            self.questions.append(f"'{text}' 과목을 찾지 못했어요. 과목 이름을 그대로 적어 주세요.")
        return found

    def _one_teacher(self, text: str) -> int | None:
        if self.staff:
            return super()._one_teacher(text)
        # 이름을 넣어 보며 가린 이름을 알아낼 수 있어서, 명단에 있는지도 알려 주지 않는다
        if STAFF_ONLY not in self.questions:
            self.questions.append(STAFF_ONLY)
        return None


def _hide_people(parsed: Parsed) -> tuple[Span, ...]:
    """'○○ 선생님'은 모델이 놓쳐도 교사 이름으로 보고 막는다."""
    people = ("TEACHER", "NEW")
    spans = [s for s in parsed.spans if s.label not in people or len(s.text) > 2]
    for m in _PERSON.finditer(parsed.text):
        if not any(s.start < m.end(1) and m.start(1) < s.end for s in spans):
            spans.append(Span("TEACHER", m[1], *m.span(1)))
    return tuple(spans)


def _when(dates: list[dt.date], periods: Iterable[int]) -> str:
    if len(dates) == (dates[-1] - dates[0]).days + 1 > 1:
        text = f"{day_name(dates[0])}~{day_name(dates[-1])}"
    else:
        text = ", ".join(map(day_name, dates))
    return f"{text} {period_name(periods)}" if periods else text


def answer_from(
    db: Session,
    parsed: Parsed,
    today: dt.date,
    *,
    staff: bool = False,
    my_class: str | None = None,
    my_teacher: int | None = None,
) -> AskAnswer:
    names = Names.load(db)
    q = Question(db, names, today, get_settings().max_period)
    q.staff = staff
    # 비로그인은 이름이 명단에 있는지에 따라 답이 달라지면 안 되므로 교사 이름을 대조하지 않는다
    parsed = confirm(parsed, names.vocabulary(teachers=staff), strict=True)
    text = parsed.text
    if not staff:
        parsed = replace(parsed, spans=_hide_people(parsed))
    q.read(parsed.spans)
    changed_only = bool(_CHANGED.search(text))
    if not q.understood and not changed_only and not _TOPIC.search(text):
        return AskAnswer(questions=[HELP])

    teacher, room, groups = q.teacher or q.new_teacher, q.room, q.groups
    if None not in (q.teacher, q.new_teacher) and q.teacher != q.new_teacher:
        q.questions.append("선생님은 한 분씩 물어봐 주세요.")
    if len({x.value for x in q.understood if x.label == LABELS["ROOM"]}) > 1:
        q.questions.append("교실은 한 곳씩 물어봐 주세요.")
    if q._bad_room:
        q.questions.append(f"'{q._bad_room[0]}' 교실을 찾지 못했어요.")
    if not q.questions and teacher is None and room is None and not groups:
        if my_teacher and (_MINE.search(text) or not my_class):
            teacher = my_teacher
        elif my_class:
            groups = names.find_groups(GroupRef(*map(int, my_class.split("-"))))
        if teacher is None and not groups:
            q.questions.append("어느 반인지 알려 주세요. 예: 1-2 내일 3교시 뭐야?")
    said = [x.text for x in q.understood if x.label == LABELS["SUBJECT"]]
    if (m := _SUBJECT_TEACHER.search(text)) and m[1] in said:
        q.questions.append(f"'{m[0]}'이 누구인지 몰라요. 학급과 과목으로 물어봐 주세요.")
    # 못 읽은 말을 빼고 답하면 틀린 답이 된다
    if missed := unread(parsed):
        words = ", ".join(f"'{word}'" for word in missed)
        q.questions.append(f"{words} 부분을 못 읽었어요. 다르게 적어 주세요.")
    if q.questions:
        return AskAnswer(questions=list(dict.fromkeys(q.questions)))

    dates = q.dates
    if not dates:
        # '수학 언제야?', '바뀐 수업 있어?'는 앞으로 일주일, 나머지는 오늘
        ahead = 6 if changed_only or _WHEN.search(text) else 0
        dates = days_between(today, today + dt.timedelta(days=ahead))

    def person(id: int) -> str:
        name = names.teachers.get(id, "?")
        return name if staff else mask_teacher(name)

    s = load_schedule(db, dates[0], dates[-1])
    lessons: list[AskLesson] = []
    for day in dates:
        base = s.base(day)

        def matches(cell: Cell) -> bool:
            return (
                (not groups or any(s.in_group(cell, g) for g in groups))
                and (teacher is None or teacher in cell.teacher_ids)
                and (room is None or room == s.room(cell))
                and (not q.subjects or cell.subject_id in q.subjects)
            )

        for cell in s.cells(day):
            old = base.get((cell.period_number, cell.group_id)) if cell.change_ids else None
            if q.periods and cell.period_number not in q.periods:
                continue
            if changed_only and not cell.change_ids:
                continue
            # 휴강이거나 다른 선생님이 들어간 수업도 '바뀐 수업'으로 찾을 수 있게 원래 수업도 본다
            gone = old is not None and (changed_only or not cell.has_lesson) and matches(old)
            if not gone and not (cell.has_lesson and matches(cell)):
                continue
            shown = cell if cell.has_lesson else old or cell
            before = None
            if old and cell.has_lesson:
                parts = [
                    names.subjects.get(old.subject_id or 0),
                    ", ".join(map(person, old.teacher_ids)),
                    names.rooms.get(s.room(old) or 0) if s.room(old) != s.room(cell) else None,
                ]
                before = " · ".join(p for p in parts if p) or None
            lessons.append(
                AskLesson(
                    date=day,
                    period_number=cell.period_number,
                    group=names.groups[cell.group_id].name,
                    subject=names.subjects.get(shown.subject_id or 0),
                    teachers=[person(t) for t in shown.teacher_ids],
                    room=names.rooms.get(s.room(shown) or 0),
                    status=cell.status,
                    before=before,
                )
            )
    if len(lessons) > MAX_LESSONS:
        return AskAnswer(questions=["수업이 너무 많아요. 날짜나 학급을 좁혀서 물어봐 주세요."])
    lessons.sort(key=lambda x: (x.date, x.period_number, x.group))
    if all(s.is_off(day) for day in dates):
        q.notes.append("공휴일·방학이거나 학기 밖이라 수업이 없어요.")

    who = [names.groups[g].name for g in groups] if not q.whole_school else ["전교"]
    who = who if len(who) <= 3 else [f"{who[0]} 등 {len(who)}개 반"]
    if teacher is not None:
        who.insert(0, f"{person(teacher)} 선생님")
    if room is not None:
        who.append(names.rooms[room])
    where = f"{_when(dates, q.periods)} {', '.join(who)}"
    what = "바뀐 수업" if changed_only else "수업"
    if q.subjects:
        what = f"{', '.join(names.subjects[i] for i in dict.fromkeys(q.subjects))} {what}"
    if not lessons:
        answer = f"{where}: {what}이 없어요."
    elif len(lessons) == 1:
        answer = _one(lessons[0])
    else:
        answer = f"{where}: {what} {len(lessons)}개예요."
    return AskAnswer(answer=answer, notes=q.notes, lessons=lessons)


def _one(x: AskLesson) -> str:
    where = f"{day_name(x.date)} {x.period_number}교시 {x.group}"
    if x.status == CellStatus.event:
        return f"{where}: 행사로 수업이 없어요."
    if x.status == CellStatus.cancelled:
        return f"{where}: {x.subject or '수업'} 휴강이에요."
    more = ", ".join([*(f"{t} 선생님" for t in x.teachers), *([x.room] if x.room else [])])
    return f"{where}: {x.subject or '수업'}" + (f" ({more})" if more else "")


def answer(db: Session, text: str, today: dt.date, **who) -> AskAnswer:
    return answer_from(db, sentence_tagger()(text), today, **who)
