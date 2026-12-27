"""방과후 강좌 편성. 강좌 = Group 하나, 한 묶음 = 두 교시의 BaseSlot 2건 (명세 14장)."""

import datetime as dt
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from hashlib import sha256
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.periods import AFTERSCHOOL_BLOCKS, block_of
from app.models.tables import (
    Change,
    ChangeScope,
    Group,
    GroupType,
    Period,
    PeriodSet,
    Room,
    SlotGroup,
    SlotLock,
    Subject,
    Teacher,
    Term,
)
from app.schemas.afterschool import (
    BlockChangeCreate,
    BlockChangeUpdate,
    CourseRead,
    CourseUpdate,
    CourseWrite,
    SessionRead,
    SessionWrite,
)
from app.schemas.base_slot import BaseSlotRead
from app.schemas.change import (
    ChangeBatchRead,
    ChangeCreate,
    ChangeRead,
    ChangeValidation,
)
from app.schemas.common import AnyPeriodNumber
from app.schemas.timetable import NamedItem
from app.services import base_slot, change
from app.services.common import (
    ConflictError,
    InvalidError,
    NotFoundError,
    begin_op,
    flush,
    write_log,
)
from app.services.guard import lock_base

_LOCK_CLASS = 8  # advisory lock 구분 번호 (학기별 강좌 편성)
WEEKDAYS = "월화수목금"
SessionKey = tuple[int, int, dt.date, dt.date | None]  # 요일, 묶음, 시작, 끝


class _GroupLog(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    type: GroupType
    grade: int | None
    name: str
    home_room_id: int | None


class _SubjectLog(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


# ---------- 조회 ----------
def _slots(db: Session, term_id: int) -> dict[int, list[BaseSlotRead]]:
    """강좌 → 그 학기의 칸들."""
    courses = set(db.scalars(select(Group.id).where(Group.type == GroupType.afterschool)))
    found: dict[int, list[BaseSlotRead]] = defaultdict(list)
    for slot in base_slot.list_slots(db, term_id=term_id):
        for group_id in courses.intersection(slot.group_ids):
            found[group_id].append(slot)
    return found


def _key(slot: BaseSlotRead) -> SessionKey:
    block = block_of(slot.period_number)
    if block is None:
        raise InvalidError("방과후 강좌에 정규 교시가 들어 있습니다")
    return slot.weekday, block, slot.effective_from, slot.effective_to


def _revision(group: Group, slots: Iterable[BaseSlotRead]) -> str:
    """이름·학년이나 칸 하나라도 바뀌면 달라진다."""
    state = (group.name, group.grade, sorted((s.id, s.version) for s in slots))
    return sha256(repr(state).encode()).hexdigest()[:16]


def _names(db: Session, model: type[Teacher] | type[Room]) -> dict[int, str]:
    return {i: n for i, n in db.execute(select(model.id, model.name))}


def _read(
    db: Session,
    groups: Sequence[Group],
    slots: dict[int, list[BaseSlotRead]],
    term_id: int,
    *,
    show: Callable[[str], str] = str,
    keep: Callable[[SessionKey], bool] = lambda key: True,
) -> list[CourseRead]:
    teachers, rooms = _names(db, Teacher), _names(db, Room)
    result = []
    for group in groups:
        mine = slots.get(group.id, [])
        # 두 교시의 내용은 같으니 묶음마다 하나만 읽는다
        sessions = {_key(s): s for s in mine}
        result.append(
            CourseRead(
                id=group.id,
                term_id=term_id,
                name=group.name,
                grade=group.grade,
                revision=_revision(group, mine),
                sessions=[
                    SessionRead(
                        weekday=key[0],
                        block=key[1],
                        effective_from=key[2],
                        effective_to=key[3],
                        teachers=[NamedItem(id=t, name=show(teachers[t])) for t in s.teacher_ids],
                        room=NamedItem(id=s.room_id, name=rooms[s.room_id]) if s.room_id else None,
                    )
                    for key, s in sorted(sessions.items(), key=lambda item: item[0][:3])
                    if keep(key)
                ],
            )
        )
    return [c for c in result if c.sessions]


def _groups(db: Session, ids: Iterable[int]) -> Sequence[Group]:
    # 배포용 Postgres의 기본 정렬(en_US)은 한글이 가나다순이 아니다
    return db.scalars(
        select(Group).where(Group.id.in_(ids)).order_by(Group.name.collate("C"))
    ).all()


def list_courses(
    db: Session, *, term_id: int, show: Callable[[str], str] = str
) -> list[CourseRead]:
    """그 학기의 강좌와 모든 시간."""
    slots = _slots(db, term_id)
    return _read(db, _groups(db, slots), slots, term_id, show=show)


def week_courses(
    db: Session, monday: dt.date, *, show: Callable[[str], str] = str
) -> list[CourseRead]:
    """그 주에 열리는 강좌와 시간만."""
    result = []
    terms = db.scalars(
        select(Term)
        .where(Term.start_date <= monday + dt.timedelta(days=4), Term.end_date >= monday)
        .order_by(Term.start_date, Term.id)
    )
    for term in terms:

        def held(key: SessionKey, term: Term = term) -> bool:
            day = monday + dt.timedelta(days=key[0] - 1)
            end = min(key[3] or term.end_date, term.end_date)
            return max(key[2], term.start_date) <= day <= end

        slots = _slots(db, term.id)
        result += _read(db, _groups(db, slots), slots, term.id, show=show, keep=held)
    return result


# ---------- 저장 ----------
def _check_sessions(db: Session, term: Term, sessions: list[SessionWrite]) -> None:
    numbers = set(
        db.scalars(
            select(Period.number).where(
                Period.period_set_id
                == select(PeriodSet.id)
                .where(PeriodSet.name == "기본", PeriodSet.term_id == term.id)
                .order_by(PeriodSet.id.desc())
                .limit(1)
                .scalar_subquery()
            )
        )
    )
    for i, s in enumerate(sessions):
        if s.effective_to < s.effective_from:
            raise InvalidError("종료일은 시작일 이후여야 합니다")
        if not term.start_date <= s.effective_from <= s.effective_to <= term.end_date:
            raise InvalidError("강좌 기간은 학기 안에 있어야 합니다")
        if not numbers.issuperset(AFTERSCHOOL_BLOCKS[s.block]):
            raise InvalidError(f"기본 교시표에 방과후{s.block} 시각을 먼저 등록하세요")
        for other in sessions[:i]:
            if (s.weekday, s.block) == (other.weekday, other.block) and _overlap(s, other):
                raise InvalidError(
                    f"{WEEKDAYS[s.weekday - 1]}요일 방과후{s.block}이 두 번 들어 있습니다"
                )


def _overlap(a: SessionWrite, b: SessionWrite | BaseSlotRead) -> bool:
    return a.effective_from <= (b.effective_to or dt.date.max) and (
        b.effective_from <= a.effective_to
    )


def _check_conflicts(
    db: Session,
    sessions: list[SessionWrite],
    others: dict[int, list[BaseSlotRead]],
) -> None:
    """다른 강좌와 교사·교실이 겹치는지. 강좌끼리 같은 시간에 열리는 것은 정상이다."""
    problems = []
    for s in sessions:
        for group_id, slots in others.items():
            hits = [
                o
                for o in slots
                if (o.weekday, o.period_number) == (s.weekday, AFTERSCHOOL_BLOCKS[s.block][0])
                and _overlap(s, o)
            ]
            shared = {t for o in hits for t in o.teacher_ids}.intersection(s.teacher_ids)
            what = [f"{db.get_one(Teacher, t).name} 선생님" for t in sorted(shared)]
            if s.room_id is not None and any(o.room_id == s.room_id for o in hits):
                what.append(f"{db.get_one(Room, s.room_id).name} 교실")
            if what:
                when = f"{WEEKDAYS[s.weekday - 1]}요일 방과후{s.block}"
                course = db.get_one(Group, group_id).name
                problems.append(f"{when}에 {', '.join(what)}이 '{course}'와 겹칩니다")
    if problems:
        more = f" 외 {len(problems) - 1}건" if len(problems) > 1 else ""
        raise ConflictError(problems[0] + more)


def _subject(db: Session, name: str, user_id: int) -> int:
    """강좌명과 같은 과목. 없으면 만든다."""
    subject = db.scalar(select(Subject).where(Subject.name == name))
    if subject is None:
        subject = Subject(name=name)
        db.add(subject)
        flush(db)
        write_log(
            db,
            entity="subjects",
            entity_id=subject.id,
            action="create",
            user_id=user_id,
            after=_SubjectLog.model_validate(subject),
        )
    return subject.id


def _write_slots(
    db: Session,
    group_id: int,
    subject_id: int,
    data: CourseWrite,
    current: list[BaseSlotRead],
    user_id: int,
) -> None:
    """같은 시간의 칸은 고쳐 쓰고, 빠진 칸은 지우고, 없던 칸은 만든다."""
    old = {(_key(s), s.period_number): s for s in current}
    for s in data.sessions:
        for period in AFTERSCHOOL_BLOCKS[s.block]:
            values: dict[str, Any] = {
                "term_id": data.term_id,
                "weekday": s.weekday,
                "period_number": period,
                "subject_id": subject_id,
                "room_id": s.room_id,
                "effective_from": s.effective_from,
                "effective_to": s.effective_to,
            }
            key = (s.weekday, s.block, s.effective_from, s.effective_to)
            base_slot.save_slot(
                db,
                old.pop((key, period), None),
                values,
                [group_id],
                s.teacher_ids,
                user_id,
            )
    for slot in old.values():
        base_slot.remove_slot(db, slot, user_id)


def _begin(db: Session, term_id: int, user_id: int) -> tuple[Term, dict[int, list[BaseSlotRead]]]:
    """같은 학기의 편성을 한 줄로 세우고 현재 상태를 읽는다."""
    lock_base(db)
    db.execute(select(func.pg_advisory_xact_lock(_LOCK_CLASS, term_id)))
    term = db.get(Term, term_id)
    if term is None:
        raise NotFoundError("학기를 찾을 수 없습니다")
    begin_op(db, user_id)
    return term, _slots(db, term_id)


def _get(db: Session, course_id: int, slots: dict[int, list[BaseSlotRead]], revision: str) -> Group:
    group = db.get(Group, course_id, with_for_update=True)
    if group is None or group.type != GroupType.afterschool or course_id not in slots:
        raise NotFoundError("방과후 강좌를 찾을 수 없습니다")
    if _revision(group, slots[course_id]) != revision:
        raise ConflictError("다른 사람이 먼저 수정했습니다. 새로고침 후 다시 시도하세요")
    return group


def _finish(db: Session, group: Group, term_id: int) -> CourseRead:
    flush(db)
    slots = _slots(db, term_id)
    [course] = _read(db, [group], slots, term_id)
    flush(db, commit=True)
    return course


def create_course(db: Session, data: CourseWrite, user_id: int) -> CourseRead:
    term, slots = _begin(db, data.term_id, user_id)
    group = db.scalar(select(Group).where(Group.code == data.name))
    if group is not None and (group.type != GroupType.afterschool or group.id in slots):
        raise ConflictError("이미 쓰고 있는 이름입니다")
    _check_sessions(db, term, data.sessions)
    _check_conflicts(db, data.sessions, slots)
    # 지난 학기에 열었던 강좌를 다시 열면 그 그룹을 이어 쓴다
    _save_group(db, group := group or Group(type=GroupType.afterschool), data, user_id)
    _write_slots(db, group.id, _subject(db, data.name, user_id), data, [], user_id)
    return _finish(db, group, data.term_id)


def update_course(db: Session, course_id: int, data: CourseUpdate, user_id: int) -> CourseRead:
    term, slots = _begin(db, data.term_id, user_id)
    group = _get(db, course_id, slots, data.revision)
    _check_sessions(db, term, data.sessions)
    current = slots.pop(course_id)
    _check_conflicts(db, data.sessions, slots)
    _save_group(db, group, data, user_id)
    _write_slots(db, group.id, _subject(db, data.name, user_id), data, current, user_id)
    return _finish(db, group, data.term_id)


def _save_group(db: Session, group: Group, data: CourseWrite, user_id: int) -> None:
    before = _GroupLog.model_validate(group) if group.id is not None else None
    if before and (group.name, group.grade) != (data.name, data.grade):
        group.version += 1
    group.code = group.name = data.name
    group.grade = data.grade
    db.add(group)
    flush(db)
    after = _GroupLog.model_validate(group)
    if after != before:
        write_log(
            db,
            entity="groups",
            entity_id=group.id,
            action="update" if before else "create",
            user_id=user_id,
            before=before,
            after=after,
        )


def delete_course(db: Session, course_id: int, term_id: int, revision: str, user_id: int) -> None:
    """그 학기의 시간과 변경을 지운다. 다른 학기에도 쓰지 않으면 강좌(그룹)까지 지운다."""
    term, slots = _begin(db, term_id, user_id)
    group = _get(db, course_id, slots, revision)
    for item in db.scalars(
        select(Change).where(
            Change.group_id == course_id, Change.date.between(term.start_date, term.end_date)
        )
    ).all():
        change.remove(db, item, user_id)
    for slot in slots[course_id]:
        base_slot.remove_slot(db, slot, user_id)
    flush(db)
    used = any(
        db.scalar(select(column).where(column == course_id).limit(1)) is not None
        for column in (SlotGroup.group_id, Change.group_id, SlotLock.group_id)
    )
    if not used:
        before = _GroupLog.model_validate(group)
        db.delete(group)
        write_log(
            db,
            entity="groups",
            entity_id=course_id,
            action="delete",
            user_id=user_id,
            before=before,
        )
    flush(db, commit=True)


# ---------- 변경 ----------
class _PeriodChange(ChangeCreate):
    period_number: AnyPeriodNumber


def _pair(data: BlockChangeCreate) -> list[_PeriodChange]:
    values = data.model_dump(exclude={"block", "version"})
    pair = uuid.uuid4()
    return [
        _PeriodChange(**values, scope=ChangeScope.group, period_number=n, swap_pair_id=pair)
        for n in AFTERSCHOOL_BLOCKS[data.block]
    ]


def create_change(db: Session, data: BlockChangeCreate, user_id: int) -> ChangeBatchRead:
    return change.create_changes(db, _pair(data), user_id, afterschool=True)


def validate_change(db: Session, data: BlockChangeCreate, user_id: int) -> ChangeValidation:
    return change.validate_changes(db, _pair(data), user_id, afterschool=True)


def update_change(
    db: Session, pair_id: uuid.UUID, data: BlockChangeUpdate, user_id: int
) -> list[ChangeRead]:
    values = data.model_dump(exclude={"block", "version"})
    periods = AFTERSCHOOL_BLOCKS[data.block]
    return change.update_pair(
        db, pair_id, data.version, [{**values, "period_number": n} for n in periods], user_id
    )
