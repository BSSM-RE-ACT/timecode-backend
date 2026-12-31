"""시간표 변경(Change) CRUD — 교체·보강·휴강·교실변경·행사."""

import datetime as dt
import uuid
from collections.abc import Callable, Iterable, Sequence
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, any_, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.core.config import get_settings
from app.models.tables import (
    BaseSlot,
    Change,
    ChangeLog,
    ChangeScope,
    ChangeType,
    Group,
    GroupParent,
    GroupType,
    SlotGroup,
    SlotTeacher,
    Teacher,
    WriteSource,
)
from app.schemas.change import (
    ChangeBatchRead,
    ChangeCreate,
    ChangeDeleted,
    ChangeRead,
    ChangeUpdate,
    ChangeValidation,
)
from app.schemas.issue import IssueRead
from app.services.common import (
    ConflictError,
    InvalidError,
    NotFoundError,
    ServiceError,
    begin_op,
    flush,
    rollback,
    write_log,
)
from app.services.guard import compare, lock_days, reject, split, take
from app.services.swap_unit import covered, linked_pairs

ENTITY = "change"
COVERED = "그 뒤에 같은 칸을 또 바꿔서 되돌릴 수 없습니다. 나중에 한 변경부터 되돌리세요"
STALE = "다른 사람이 먼저 수정했습니다. 새로고침 후 다시 시도하세요"


def _check(c: Change) -> None:
    """scope·type에 따라 꼭 있어야 하는 값 확인."""
    if c.scope == ChangeScope.group and c.group_id is None:
        raise InvalidError("scope=group이면 group_id가 필요합니다")
    if c.scope == ChangeScope.teacher and c.teacher_id is None:
        raise InvalidError("scope=teacher이면 teacher_id가 필요합니다")
    if c.type == ChangeType.substitute and c.new_teacher_id is None:
        raise InvalidError("보강(substitute)이면 new_teacher_id가 필요합니다")
    if c.type == ChangeType.room and c.room_id is None:
        raise InvalidError("교실변경(room)이면 room_id가 필요합니다")


def _check_groups(db: Session, changes: Iterable[Change], *, afterschool: bool) -> None:
    """방과후 강좌는 묶음 단위로만 바꾼다. 정규 변경이 강좌에, 강좌 변경이 반에 걸리지 않게 한다."""
    ids = {c.group_id for c in changes if c.group_id is not None}
    with db.no_autoflush:  # 저장은 flush()에서만 해야 DB 오류가 알아볼 수 있는 응답이 된다
        types = db.scalars(select(Group.type).where(Group.id.in_(ids))).all()
    if afterschool and any(t != GroupType.afterschool for t in types):
        raise InvalidError("방과후 강좌만 고를 수 있습니다")
    if not afterschool and GroupType.afterschool in types:
        raise InvalidError("방과후 강좌는 방과후 변경으로 등록하세요")


def _check_co_teachers(db: Session, changes: Iterable[Change]) -> None:
    """배열이라 외래 키가 없다. 없는 교사가 저장되지 않게 직접 확인한다."""
    ids: set[int] = set()
    for c in changes:
        if c.co_teacher_ids and c.new_teacher_id is None:
            raise InvalidError("co_teacher_ids는 new_teacher_id와 함께 보내야 합니다")
        ids |= set(c.co_teacher_ids)
    if not ids:
        return
    with db.no_autoflush:
        # 확인한 뒤 저장하기 전에 지워지지 않게 잡아 둔다
        found = set(db.scalars(select(Teacher.id).where(Teacher.id.in_(ids)).with_for_update()))
    if ids - found:
        raise NotFoundError("교사를 찾을 수 없습니다")


def _get(db: Session, change_id: int) -> Change:
    change = db.get(Change, change_id)
    if change is None:
        raise NotFoundError("변경 내역을 찾을 수 없습니다")
    return change


def _open(
    db: Session,
    where: ColumnElement[bool],
    more_days: Iterable[dt.date | None] = (),
) -> tuple[list[Change], set[dt.date]]:
    """고치거나 지울 변경을 잠근다. 등록과 같은 순서(날짜 → 행)로 잠가야 서로 막히지 않는다."""
    q = select(Change).where(where).order_by(Change.period_number, Change.id)
    q = q.execution_options(populate_existing=True)
    found = {c.id: c.date for c in db.scalars(q)}
    if not found:
        raise NotFoundError("변경 내역을 찾을 수 없습니다")
    days = {*found.values(), *(d for d in more_days if d is not None)}
    lock_days(db, days)
    changes = list(db.scalars(q.with_for_update()))
    if {c.id: c.date for c in changes} != found:
        raise ConflictError(STALE)
    return changes, days


def _aware(at: dt.datetime) -> dt.datetime:
    """시간대가 없으면 한국 시간으로 본다."""
    return at if at.tzinfo else at.replace(tzinfo=ZoneInfo(get_settings().tz))


def _affects(group_ids: set[int]) -> ColumnElement[bool]:
    """그 그룹들의 시간표에 걸릴 수 있는 변경: 전교, 그 그룹(과 소속 반), 그 그룹을 맡은 교사."""
    parents = select(GroupParent.parent_group_id).where(GroupParent.group_id.in_(group_ids))
    teaches = (
        select(BaseSlot.id)
        .join(SlotGroup, SlotGroup.slot_id == BaseSlot.id)
        .join(SlotTeacher, SlotTeacher.slot_id == BaseSlot.id)
        .where(
            SlotGroup.group_id.in_(group_ids),
            SlotTeacher.teacher_id == Change.teacher_id,
            BaseSlot.weekday == func.extract("isodow", Change.date),
            BaseSlot.effective_from <= Change.date,
            BaseSlot.effective_to.is_(None) | (BaseSlot.effective_to >= Change.date),
            Change.period_number.is_(None) | (BaseSlot.period_number == Change.period_number),
        )
    )
    other = aliased(Change)
    took_over = select(other.id).where(  # 교체·보강으로 그 시간을 맡게 된 교사
        other.scope == ChangeScope.group,
        other.date == Change.date,
        or_(
            other.new_teacher_id == Change.teacher_id,
            Change.teacher_id == any_(other.co_teacher_ids),
        ),
        other.group_id.in_(group_ids) | other.group_id.in_(parents),
        Change.period_number.is_(None)
        | other.period_number.is_(None)
        | (other.period_number == Change.period_number),
    )
    return or_(
        Change.scope == ChangeScope.all,
        and_(
            Change.scope == ChangeScope.group,
            Change.group_id.in_(group_ids) | Change.group_id.in_(parents),
        ),
        and_(Change.scope == ChangeScope.teacher, teaches.exists() | took_over.exists()),
    )


def list_changes(
    db: Session,
    *,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    group_id: int | None = None,
    groups: Iterable[int] = (),
    teacher_id: int | None = None,
    type: ChangeType | None = None,
    since: dt.datetime | None = None,
) -> list[ChangeRead]:
    q = select(Change).order_by(Change.date, Change.period_number.nulls_first(), Change.id)
    if date_from is not None:
        q = q.where(Change.date >= date_from)
    if date_to is not None:
        q = q.where(Change.date <= date_to)
    if group_id is not None:
        q = q.where(Change.group_id == group_id)
    if groups := set(groups):
        q = q.where(_affects(groups))
    if teacher_id is not None:
        q = q.where(Change.teacher_id == teacher_id)
    if type is not None:
        q = q.where(Change.type == type)
    if since is not None:
        # 같은 시각에 저장된 것을 놓치지 않도록 경계를 포함한다
        q = q.where(Change.updated_at >= _aware(since))
    return [ChangeRead.model_validate(c) for c in db.scalars(q)]


def list_deleted(db: Session, since: dt.datetime) -> list[ChangeDeleted]:
    """since 이후 지워진 변경. 지웠다가 되살린 것은 빠진다."""
    deleted_at = func.max(ChangeLog.created_at)
    rows = db.execute(
        select(ChangeLog.entity_id, deleted_at)
        .where(
            ChangeLog.entity == ENTITY,
            ChangeLog.action == "delete",
            ChangeLog.created_at >= _aware(since),
            ~select(Change.id).where(Change.id == ChangeLog.entity_id).exists(),
        )
        .group_by(ChangeLog.entity_id)
        .order_by(deleted_at, ChangeLog.entity_id)
    )
    return [ChangeDeleted(id=i, deleted_at=at) for i, at in rows]


def get_change(db: Session, change_id: int) -> ChangeRead:
    return ChangeRead.model_validate(_get(db, change_id))


def _add(
    db: Session, items: Sequence[ChangeCreate], user_id: int, *, afterschool: bool = False
) -> tuple[list[Change], list[IssueRead], list[IssueRead]]:
    """저장(flush)까지만 하고 새로 생긴 충돌·경고를 돌려준다. 커밋·롤백은 호출한 쪽에서."""
    changes = [Change(**i.model_dump(), created_by=user_id, source=WriteSource.web) for i in items]
    for change in changes:
        _check(change)
    _check_groups(db, changes, afterschool=afterschool)
    _check_co_teachers(db, changes)
    # 교체 2건을 같이 보내면 자동으로 묶는다
    swaps = [c for c in changes if c.type == ChangeType.swap]
    if len(swaps) == 2 and all(c.swap_pair_id is None for c in swaps):
        swaps[0].swap_pair_id = swaps[1].swap_pair_id = uuid.uuid4()

    days = {c.date for c in changes}
    lock_days(db, days)
    before = take(db, days)
    db.add_all(changes)
    flush(db)
    conflicts, warnings = split(db, compare(before, take(db, days)))
    return changes, conflicts, warnings


def create_changes(
    db: Session,
    items: Sequence[ChangeCreate],
    user_id: int,
    *,
    afterschool: bool = False,
    verify: Callable[[], None] | None = None,
) -> ChangeBatchRead:
    """여러 건을 한꺼번에 등록. 하나라도 충돌하면 전부 취소.

    verify: 충돌 검증 뒤 커밋 전에 부르는 추가 검사. ServiceError를 내면 전부 취소.
    """
    changes, conflicts, warnings = _add(db, items, user_id, afterschool=afterschool)
    reject(db, conflicts)
    if verify is not None:
        try:
            verify()
        except ServiceError:
            rollback(db)
            raise
    reads = [ChangeRead.model_validate(c) for c in changes]
    begin_op(db, user_id)
    for after in reads:
        write_log(
            db, entity=ENTITY, entity_id=after.id, action="create", user_id=user_id, after=after
        )
    flush(db, commit=True)
    return ChangeBatchRead(changes=reads, warnings=warnings)


def create_change(db: Session, data: ChangeCreate, user_id: int) -> ChangeRead:
    return create_changes(db, [data], user_id).changes[0]


def validate_changes(
    db: Session, items: Sequence[ChangeCreate], user_id: int, *, afterschool: bool = False
) -> ChangeValidation:
    """등록했을 때의 충돌·경고만 알려주고 저장하지 않는다."""
    _, conflicts, warnings = _add(db, items, user_id, afterschool=afterschool)
    rollback(db)
    # 저장하지 않은 변경의 id는 의미가 없으니 뺀다
    unsaved = [i.model_copy(update={"change_ids": []}) for i in conflicts + warnings]
    n = len(conflicts)
    return ChangeValidation(ok=n == 0, conflicts=unsaved[:n], warnings=unsaved[n:])


def update_change(db: Session, change_id: int, data: ChangeUpdate, user_id: int) -> ChangeRead:
    values = data.model_dump(exclude_unset=True, exclude={"version"})
    [change], days = _open(db, Change.id == change_id, [data.date])
    return _update(db, [(change, values)], days, data.version, user_id)[0]


def update_pair(
    db: Session,
    pair_id: uuid.UUID,
    version: int,
    values: list[dict[str, Any]],
    user_id: int,
) -> list[ChangeRead]:
    """방과후 변경 2건을 함께 고친다. values는 교시 순."""
    changes, days = _open(db, Change.swap_pair_id == pair_id, [v.get("date") for v in values])
    _check_groups(db, changes, afterschool=True)
    targets = list(zip(changes, values, strict=True))
    return _update(db, targets, days, version, user_id, afterschool=True)


def _update(
    db: Session,
    targets: list[tuple[Change, dict[str, Any]]],
    days: set[dt.date],
    version: int,
    user_id: int,
    *,
    afterschool: bool = False,
) -> list[ChangeRead]:
    if any(change.version != version for change, _ in targets):
        raise ConflictError(STALE)
    before = [ChangeRead.model_validate(change) for change, _ in targets]
    snapshot = take(db, days)

    for change, values in targets:
        for key, value in values.items():
            setattr(change, key, value)
        _check(change)
        change.version += 1
    _check_groups(db, [change for change, _ in targets], afterschool=afterschool)
    _check_co_teachers(db, [change for change, _ in targets])
    flush(db)
    conflicts, _ = split(db, compare(snapshot, take(db, days)))
    reject(db, conflicts)

    after = [ChangeRead.model_validate(change) for change, _ in targets]
    begin_op(db, user_id)
    for old, new in zip(before, after, strict=True):
        write_log(
            db,
            entity=ENTITY,
            entity_id=new.id,
            action="update",
            user_id=user_id,
            before=old,
            after=new,
        )
    flush(db, commit=True)
    return after


def delete_change(db: Session, change_id: int, user_id: int, version: int | None = None) -> None:
    """교체(swap)는 swap_pair_id로 묶인 짝도 함께 지운다 (명세 4장).

    세 수업 돌리기처럼 여러 쌍이 이어진 교체는 전부 함께 지운다.
    지운 뒤에 원래 수업이 되살아나며 겹치거나, 고정된 칸이 달라지면 지우지 않는다.
    """
    found = _get(db, change_id)
    changes, days = _open(
        db,
        Change.id == change_id
        if found.swap_pair_id is None
        else Change.swap_pair_id.in_(linked_pairs(db, found)),
    )
    target = next((c for c in changes if c.id == change_id), None)
    if target is None or version not in (None, target.version):
        raise ConflictError(STALE)
    if covered(db, {0: {c.id: ChangeRead.model_validate(c).model_dump() for c in changes}}):
        raise ConflictError(COVERED)
    snapshot = take(db, days)
    begin_op(db, user_id)
    for change in changes:
        remove(db, change, user_id)
    flush(db)
    conflicts, _ = split(db, compare(snapshot, take(db, days)))
    reject(db, conflicts)
    flush(db, commit=True)


def remove(db: Session, change: Change, user_id: int) -> None:
    """이력을 남기고 지운다. 커밋은 호출한 쪽에서."""
    before = ChangeRead.model_validate(change)
    db.delete(change)
    write_log(
        db, entity=ENTITY, entity_id=change.id, action="delete", user_id=user_id, before=before
    )
