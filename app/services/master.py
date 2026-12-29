"""기준 데이터 CRUD. 표마다 다른 검사만 Resource에 적고 나머지 절차는 같다."""

import datetime as dt
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import any_, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.tables import (
    BaseSlot,
    Change,
    DaySchedule,
    DeviceSubscription,
    Group,
    GroupParent,
    GroupType,
    Holiday,
    Period,
    PeriodSet,
    Room,
    Roster,
    RosterKind,
    Subject,
    Teacher,
    Term,
    User,
)
from app.schemas import master as m
from app.services.common import (
    ConflictError,
    InvalidError,
    NotFoundError,
    begin_op,
    flush,
    write_log,
)
from app.services.guard import compare, lock_base, lock_days, reject, split, take
from app.services.restore import PARENTS, day_id

STALE = "다른 사람이 먼저 수정했습니다. 새로고침 후 다시 시도하세요"
BASIC = "기본"  # 따로 정하지 않은 날에 쓰는 교시표

Row = Any
Key = int | dt.date


@dataclass(frozen=True)
class Resource:
    model: Any
    write: type[m.Write]
    patch: type[m.Patch]
    read: type[m.Versioned]
    entity: str = ""  # 비면 표 이름
    order: tuple[Any, ...] = ()
    where: Any = None
    # (db, 저장할 내용, 고치기 전 항목) → 저장하면 안 될 때 ServiceError
    check: Callable[[Session, Any, Row | None], None] | None = None
    # 겹침이 새로 생길 수 있는 날짜
    days: Callable[[Session, Any, Row | None], Iterable[dt.date]] | None = None
    before_delete: Callable[[Session, Row, int], None] | None = None
    to_read: Callable[[Session, Sequence[Row]], list[Any]] | None = None

    @property
    def by_day(self) -> bool:
        """날짜가 키인 표. 시간표에 바로 드러나서 실행 취소도 된다."""
        return "date" in self.model.__table__.primary_key.columns


# ---------- 표마다 다른 검사 ----------
def _check_term(db: Session, data: m.TermWrite, old: Term | None) -> None:
    other = db.scalar(
        select(Term.code)
        .where(Term.start_date <= data.end_date, Term.end_date >= data.start_date)
        .where(Term.id != (old.id if old else 0))
        .limit(1)
    )
    if other is not None:
        raise ConflictError(f"{other} 학기와 기간이 겹칩니다")
    if old is None:
        return
    lost = db.scalar(
        select(DaySchedule.date)
        .join(PeriodSet, PeriodSet.id == DaySchedule.period_set_id)
        .where(PeriodSet.term_id == old.id)
        .where(~DaySchedule.date.between(data.start_date, data.end_date))
        .limit(1)
    )
    if lost is not None:
        raise ConflictError(f"{lost}의 교시표 변경이 학기 밖에 남습니다. 먼저 지우세요")


def _numbers_in_use(db: Session, term_id: int) -> set[int]:
    return set(db.scalars(select(BaseSlot.period_number).where(BaseSlot.term_id == term_id)))


def _check_period_set(db: Session, data: m.PeriodSetWrite, old: PeriodSet | None) -> None:
    if db.get(Term, data.term_id) is None:
        raise NotFoundError("학기를 찾을 수 없습니다")
    same_name = select(PeriodSet.id).where(
        PeriodSet.term_id == data.term_id,
        PeriodSet.name == data.name,
        PeriodSet.id != (old.id if old else 0),
    )
    if db.scalar(same_name.limit(1)) is not None:
        raise ConflictError(f"이 학기에 {data.name} 교시표가 이미 있습니다")
    if old is None or old.name != BASIC:
        return
    if data.name != BASIC:
        raise InvalidError("기본 교시표의 이름은 바꿀 수 없습니다")
    had = set(db.scalars(select(Period.number).where(Period.period_set_id == old.id)))
    gone = (had - {p.number for p in data.periods}) & _numbers_in_use(db, old.term_id)
    if gone:
        raise ConflictError(f"수업이 있는 {min(gone)}교시는 기본 교시표에서 뺄 수 없습니다")


def _delete_period_set(db: Session, old: PeriodSet, _: int) -> None:
    if old.name == BASIC and _numbers_in_use(db, old.term_id):
        raise ConflictError("수업이 있는 학기의 기본 교시표는 지울 수 없습니다")
    if db.scalar(select(DaySchedule.date).where(DaySchedule.period_set_id == old.id).limit(1)):
        raise ConflictError("이 교시표를 쓰는 날이 있어 지울 수 없습니다")
    db.execute(delete(Period).where(Period.period_set_id == old.id))


def _read_period_sets(db: Session, rows: Sequence[PeriodSet]) -> list[m.PeriodSetRead]:
    periods: dict[int, list[Period]] = {r.id: [] for r in rows}
    q = select(Period).where(Period.period_set_id.in_(periods)).order_by(Period.number)
    for p in db.scalars(q.execution_options(populate_existing=True)):
        periods[p.period_set_id].append(p)
    return [
        m.PeriodSetRead(
            id=r.id,
            term_id=r.term_id,
            name=r.name,
            version=r.version,
            periods=[m.PeriodTime.model_validate(p) for p in periods[r.id]],
        )
        for r in rows
    ]


def _set_periods(db: Session, set_id: int, periods: list[m.PeriodTime]) -> None:
    """같은 교시는 고쳐 쓴다. 업로드를 되돌릴 때 그 행을 찾기 때문이다."""
    old = {p.number: p for p in db.scalars(select(Period).where(Period.period_set_id == set_id))}
    for p in periods:
        row = old.pop(p.number, None) or Period(period_set_id=set_id, number=p.number)
        row.start_time, row.end_time = p.start_time, p.end_time
        db.add(row)
    for row in old.values():
        db.delete(row)


def _check_holiday(db: Session, data: m.HolidayWrite, old: Holiday | None) -> None:
    if old is None and db.get(Holiday, data.date) is not None:
        raise ConflictError("이미 휴일로 등록된 날짜입니다")


def _check_day_schedule(db: Session, data: m.DayScheduleWrite, old: DaySchedule | None) -> None:
    if old is None and db.get(DaySchedule, data.date) is not None:
        raise ConflictError("이미 교시표를 바꾼 날짜입니다")
    period_set = db.get(PeriodSet, data.period_set_id)
    if period_set is None:
        raise NotFoundError("교시표를 찾을 수 없습니다")
    term = db.get_one(Term, period_set.term_id)
    if not term.start_date <= data.date <= term.end_date:
        raise InvalidError("그 날짜가 속한 학기의 교시표를 고르세요")


def _own_day(_: Session, data: Any, old: Row | None) -> list[dt.date]:
    return [old.date if old else data.date]


def _check_teacher(db: Session, data: m.TeacherWrite, old: Teacher | None) -> None:
    if data.roster_id is None or (old and old.roster_id == data.roster_id):
        return
    roster = db.get(Roster, data.roster_id)
    if roster is None:
        raise NotFoundError("교직원 명단에서 찾을 수 없습니다")
    if roster.kind != RosterKind.teacher:
        raise InvalidError("명단에서 교사로 등록된 사람만 연결할 수 있습니다")
    if db.scalar(select(Teacher.id).where(Teacher.roster_id == data.roster_id).limit(1)):
        raise ConflictError("이미 다른 교사와 연결된 명단입니다")


def _check_roster(db: Session, data: m.RosterWrite, old: Roster | None) -> None:
    if old is None or old.email != data.email:
        domain = get_settings().allowed_domain.lower()
        if not data.email.endswith(f"@{domain}"):
            raise InvalidError(f"@{domain} 학교 계정을 입력하세요")
        q = select(Roster.id).where(func.lower(Roster.email) == data.email)
        if db.scalar(q.where(Roster.id != (old.id if old else 0)).limit(1)) is not None:
            raise ConflictError("이미 명단에 있는 이메일입니다")
    if old and old.kind != data.kind and _teacher_of(db, old) is not None:
        raise ConflictError("교사와 연결된 명단은 구분을 바꿀 수 없습니다")


def _teacher_of(db: Session, roster: Roster) -> str | None:
    return db.scalar(select(Teacher.name).where(Teacher.roster_id == roster.id).limit(1))


def _delete_teacher(db: Session, old: Teacher, _: int) -> None:
    # changes.co_teacher_ids는 배열이라 외래 키가 막아 주지 않는다
    if db.scalar(select(Change.id).where(old.id == any_(Change.co_teacher_ids)).limit(1)):
        raise ConflictError("시간표 변경에 들어 있는 교사라 지울 수 없습니다")


def _delete_roster(db: Session, old: Roster, _: int) -> None:
    if _teacher_of(db, old) is not None:
        raise ConflictError("교사와 연결된 명단입니다. 교사에서 연결을 먼저 푸세요")
    db.execute(update(User).where(User.roster_id == old.id).values(roster_id=None))


def _read_roster(db: Session, rows: Sequence[Roster]) -> list[m.RosterRead]:
    q = select(User.roster_id, User.id).where(User.roster_id.in_([r.id for r in rows]))
    users: dict[int, int] = {roster_id: user_id for roster_id, user_id in db.execute(q)}
    return [
        m.RosterRead(
            id=r.id,
            email=r.email,
            name=r.name,
            kind=r.kind,
            version=r.version,
            user_id=users.get(r.id, r.user_id),
        )
        for r in rows
    ]


def _check_group(db: Session, data: m.GroupWrite, old: Group | None) -> None:
    if data.home_room_id is not None and db.get(Room, data.home_room_id) is None:
        raise NotFoundError("교실을 찾을 수 없습니다")
    _check_homeroom_teacher(db, data, old)
    if old is None or old.type == data.type:
        return
    linked = select(GroupParent.group_id).where(
        (GroupParent.group_id == old.id) | (GroupParent.parent_group_id == old.id)
    )
    if db.scalar(linked.limit(1)) is not None:
        raise ConflictError("소속반이 연결된 학급은 유형을 바꿀 수 없습니다")


def _check_homeroom_teacher(db: Session, data: m.GroupWrite, old: Group | None) -> None:
    teacher_id = data.homeroom_teacher_id
    if teacher_id is None:
        return
    if data.type != GroupType.class_.value:
        raise InvalidError("담임은 학급에만 지정할 수 있습니다")
    if db.get(Teacher, teacher_id) is None:
        raise NotFoundError("교사를 찾을 수 없습니다")
    taken = select(Group.name).where(
        Group.homeroom_teacher_id == teacher_id, Group.id != (old.id if old else 0)
    )
    if name := db.scalar(taken.limit(1)):
        raise ConflictError(f"이미 {name} 담임인 교사입니다")


def _home_room_days(db: Session, data: m.GroupWrite, old: Group | None) -> list[dt.date]:
    """홈교실을 바꾸면 교실을 비워 둔 수업이 모두 옮겨 간다. 앞으로 남은 날만 본다."""
    if old is None or data.home_room_id is None or old.home_room_id == data.home_room_id:
        return []
    today = dt.date.today()
    days = []
    for term in db.scalars(select(Term).where(Term.end_date >= today)):
        day = max(term.start_date, today)
        while day <= term.end_date:
            if day.isoweekday() <= 5:
                days.append(day)
            day += dt.timedelta(days=1)
    return days


def _delete_group(db: Session, old: Group, user_id: int) -> None:
    parents = sorted(
        db.scalars(select(GroupParent.parent_group_id).where(GroupParent.group_id == old.id))
    )
    if parents:
        db.execute(delete(GroupParent).where(GroupParent.group_id == old.id))
        write_log(
            db,
            entity=PARENTS,
            entity_id=old.id,
            action="delete",
            user_id=user_id,
            before={"parent_group_ids": parents},
        )
    db.execute(
        update(DeviceSubscription)
        .where(DeviceSubscription.group_ids.any(old.id))
        .values(group_ids=func.array_remove(DeviceSubscription.group_ids, old.id))
    )


RESOURCES: dict[str, Resource] = {
    "terms": Resource(
        Term, m.TermWrite, m.TermPatch, m.TermRead, order=(Term.start_date,), check=_check_term
    ),
    "period-sets": Resource(
        PeriodSet,
        m.PeriodSetWrite,
        m.PeriodSetPatch,
        m.PeriodSetRead,
        order=(PeriodSet.id,),
        check=_check_period_set,
        before_delete=_delete_period_set,
        to_read=_read_period_sets,
    ),
    "day-schedules": Resource(
        DaySchedule,
        m.DayScheduleWrite,
        m.DaySchedulePatch,
        m.DayScheduleRead,
        entity="day_schedule",
        order=(DaySchedule.date,),
        check=_check_day_schedule,
        days=_own_day,
    ),
    "holidays": Resource(
        Holiday,
        m.HolidayWrite,
        m.HolidayPatch,
        m.HolidayRead,
        entity="holiday",
        order=(Holiday.date,),
        check=_check_holiday,
        days=_own_day,
    ),
    "teachers": Resource(
        Teacher,
        m.TeacherWrite,
        m.TeacherPatch,
        m.TeacherRead,
        order=(Teacher.name, Teacher.id),
        check=_check_teacher,
        before_delete=_delete_teacher,
    ),
    "rooms": Resource(Room, m.RoomWrite, m.RoomPatch, m.RoomRead, order=(Room.name,)),
    "subjects": Resource(
        Subject, m.SubjectWrite, m.SubjectPatch, m.SubjectRead, order=(Subject.name,)
    ),
    # 방과후 강좌도 groups에 있지만 강좌 편성 화면에서만 다룬다
    "groups": Resource(
        Group,
        m.GroupWrite,
        m.GroupPatch,
        m.GroupRead,
        order=(Group.grade, Group.code),
        where=Group.type != GroupType.afterschool,
        check=_check_group,
        days=_home_room_days,
        before_delete=_delete_group,
    ),
    "roster": Resource(
        Roster,
        m.RosterWrite,
        m.RosterPatch,
        m.RosterRead,
        order=(Roster.name, Roster.id),
        check=_check_roster,
        before_delete=_delete_roster,
        to_read=_read_roster,
    ),
}


# ---------- 공통 절차 ----------
def _read(db: Session, r: Resource, rows: Sequence[Row]) -> list[Any]:
    if r.to_read is not None:
        return r.to_read(db, rows)
    return [r.read.model_validate(row) for row in rows]


def list_all(db: Session, r: Resource) -> list[Any]:
    q = select(r.model).order_by(*r.order)
    return _read(db, r, db.scalars(q if r.where is None else q.where(r.where)).all())


def _open(db: Session, r: Resource, key: Key, version: int | None) -> Row:
    lock_base(db)
    row = db.get(r.model, key, with_for_update=True, populate_existing=True)
    if row is None or getattr(row, "type", None) == GroupType.afterschool:
        raise NotFoundError("이미 지워졌거나 없는 항목입니다")
    if version not in (None, row.version):
        raise ConflictError(STALE)
    return row


def _apply(
    db: Session,
    r: Resource,
    row: Row | None,
    data: Any,
    user_id: int,
    write: Callable[[], Row | None],
    commit: bool,
) -> Any:
    """write를 실행하고, 시간표에 새로 겹치는 수업이 생기면 전부 취소한다."""
    days = sorted(set(r.days(db, data, row))) if r.days else []
    before = _read(db, r, [row])[0] if row is not None else None
    lock_days(db, days)
    snapshot = take(db, days)
    if r.by_day:
        begin_op(db, user_id)
    saved = write()
    flush(db)
    if days:
        db.expire_all()
        conflicts, _ = split(db, compare(snapshot, take(db, days), locks=False))
        reject(db, conflicts)
    after = _read(db, r, [saved])[0] if saved is not None else None
    shown = after or before
    write_log(
        db,
        entity=r.entity or r.model.__tablename__,
        entity_id=day_id(shown.date) if r.by_day else shown.id,
        action="update" if before and after else "create" if after else "delete",
        user_id=user_id,
        before=before,
        after=after,
    )
    flush(db, commit=commit)
    return after


def _fill(db: Session, row: Row, data: BaseModel) -> Row:
    for name in type(data).model_fields:
        if name != "periods":
            setattr(row, name, getattr(data, name))
    db.add(row)
    if isinstance(data, m.PeriodSetWrite):
        flush(db)
        _set_periods(db, row.id, data.periods)
    return row


# commit=False: 여러 항목을 한 트랜잭션으로 저장할 때. 부른 쪽이 커밋한다.
def create(db: Session, r: Resource, data: m.Write, user_id: int, *, commit: bool = True) -> Any:
    lock_base(db)
    if r.check:
        r.check(db, data, None)
    return _apply(db, r, None, data, user_id, lambda: _fill(db, r.model(), data), commit)


def edit(
    db: Session, r: Resource, key: Key, patch: m.Patch, user_id: int, *, commit: bool = True
) -> Any:
    row = _open(db, r, key, patch.version)
    current = _read(db, r, [row])[0].model_dump()
    values = patch.model_dump(exclude_unset=True, exclude={"version"})
    try:
        data = r.write.model_validate(current | values)
    except ValidationError as e:
        # 합쳐 놓고 보니 맞지 않는 값 (시작일만 고쳤는데 종료일보다 늦는 등)
        raise InvalidError(_message(e)) from e
    if r.check:
        r.check(db, data, row)

    def write() -> Row:
        row.version += 1
        return _fill(db, row, data)

    return _apply(db, r, row, data, user_id, write, commit)


def _message(e: ValidationError) -> str:
    error = e.errors()[0]
    if error["type"] == "value_error":
        return str(error["ctx"]["error"])
    return "필수 값이 비었거나 형식이 맞지 않습니다"


def remove(
    db: Session,
    r: Resource,
    key: Key,
    version: int | None,
    user_id: int,
    *,
    commit: bool = True,
) -> None:
    row = _open(db, r, key, version)

    def write() -> None:
        if r.before_delete:
            r.before_delete(db, row, user_id)
        db.delete(row)

    # 지울 때 겹침이 생길 수 있는 것은 날짜가 키인 휴일·교시표뿐이다
    data = r.write.model_construct(home_room_id=None)
    try:
        _apply(db, r, row, data, user_id, write, commit)
    except ConflictError as e:
        if isinstance(e.__cause__, IntegrityError):
            raise ConflictError("다른 데이터가 쓰고 있어 지울 수 없습니다") from e
        raise
