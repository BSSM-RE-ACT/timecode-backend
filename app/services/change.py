"""시간표 변경(Change) CRUD — 교체·보강·휴강·교실변경·행사."""

import datetime as dt
import uuid
from collections.abc import Callable, Iterable, Sequence
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import Session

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
from app.schemas.issue import IssueRead, Severity
from app.services.common import (
    ConflictError,
    InvalidError,
    NotFoundError,
    ServiceError,
    flush,
    write_log,
)
from app.services.conflict import Issue, find_issues, new_issues, with_names
from app.services.schedule import load_schedule

ENTITY = "change"
_LOCK_CLASS = 7  # advisory lock 구분 번호 (날짜별 변경 등록)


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


def lock_days(db: Session, days: Iterable[dt.date]) -> None:
    """같은 날짜의 등록을 한 줄로 세운다. 동시에 검증을 통과해 겹치는 걸 막는다."""
    for day in sorted(days):
        db.execute(select(func.pg_advisory_xact_lock(_LOCK_CLASS, day.toordinal())))


def _find(db: Session, days: Iterable[dt.date]) -> list[Issue]:
    return [i for day in sorted(days) for i in find_issues(load_schedule(db, day, day), day)]


def _split(db: Session, issues: list[Issue]) -> tuple[list[IssueRead], list[IssueRead]]:
    """(등록을 막는 충돌, 알려주기만 하는 경고)"""
    reads = [IssueRead.model_validate(i) for i in with_names(db, issues)]
    return (
        [r for r in reads if r.severity == Severity.error],
        [r for r in reads if r.severity == Severity.warning],
    )


def _reject(db: Session, conflicts: list[IssueRead]) -> None:
    if not conflicts:
        return
    db.rollback()
    more = f" 외 {len(conflicts) - 1}건" if len(conflicts) > 1 else ""
    raise ConflictError(
        f"시간표가 충돌합니다. {conflicts[0].message}{more}",
        conflicts=[c.model_dump(mode="json") for c in conflicts],
    )


def _get(db: Session, change_id: int, *, lock: bool = False) -> Change:
    change = db.get(Change, change_id, with_for_update=lock)
    if change is None:
        raise NotFoundError("변경 내역을 찾을 수 없습니다")
    return change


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
    return or_(
        Change.scope == ChangeScope.all,
        and_(
            Change.scope == ChangeScope.group,
            Change.group_id.in_(group_ids) | Change.group_id.in_(parents),
        ),
        and_(Change.scope == ChangeScope.teacher, teaches.exists()),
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
    # 교체 2건을 같이 보내면 자동으로 묶는다
    swaps = [c for c in changes if c.type == ChangeType.swap]
    if len(swaps) == 2 and all(c.swap_pair_id is None for c in swaps):
        swaps[0].swap_pair_id = swaps[1].swap_pair_id = uuid.uuid4()

    days = {c.date for c in changes}
    lock_days(db, days)
    before = _find(db, days)
    db.add_all(changes)
    flush(db)
    conflicts, warnings = _split(db, new_issues(before, _find(db, days)))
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
    _reject(db, conflicts)
    if verify is not None:
        try:
            verify()
        except ServiceError:
            db.rollback()
            raise
    reads = [ChangeRead.model_validate(c) for c in changes]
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
    db.rollback()
    # 저장하지 않은 변경의 id는 의미가 없으니 뺀다
    unsaved = [i.model_copy(update={"change_ids": []}) for i in conflicts + warnings]
    n = len(conflicts)
    return ChangeValidation(ok=n == 0, conflicts=unsaved[:n], warnings=unsaved[n:])


def update_change(db: Session, change_id: int, data: ChangeUpdate, user_id: int) -> ChangeRead:
    change = _get(db, change_id, lock=True)
    values = data.model_dump(exclude_unset=True, exclude={"version"})
    return _update(db, [(change, values)], data.version, user_id)[0]


def update_pair(
    db: Session,
    pair_id: uuid.UUID,
    version: int,
    values: list[dict[str, Any]],
    user_id: int,
) -> list[ChangeRead]:
    """방과후 변경 2건을 함께 고친다. values는 교시 순."""
    changes = db.scalars(
        select(Change)
        .where(Change.swap_pair_id == pair_id)
        .order_by(Change.period_number)
        .with_for_update()
    ).all()
    if not changes:
        raise NotFoundError("변경 내역을 찾을 수 없습니다")
    _check_groups(db, changes, afterschool=True)
    return _update(db, list(zip(changes, values, strict=True)), version, user_id, afterschool=True)


def _update(
    db: Session,
    targets: list[tuple[Change, dict[str, Any]]],
    version: int,
    user_id: int,
    *,
    afterschool: bool = False,
) -> list[ChangeRead]:
    if any(change.version != version for change, _ in targets):
        raise ConflictError("다른 사람이 먼저 수정했습니다. 새로고침 후 다시 시도하세요")
    before = [ChangeRead.model_validate(change) for change, _ in targets]
    days = {values.get("date") or change.date for change, values in targets}
    lock_days(db, days)
    issues = _find(db, days)

    for change, values in targets:
        for key, value in values.items():
            setattr(change, key, value)
        _check(change)
        change.version += 1
    _check_groups(db, [change for change, _ in targets], afterschool=afterschool)
    flush(db)
    conflicts, _ = _split(db, new_issues(issues, _find(db, days)))
    _reject(db, conflicts)

    after = [ChangeRead.model_validate(change) for change, _ in targets]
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


def delete_change(db: Session, change_id: int, user_id: int) -> None:
    """교체(swap)는 swap_pair_id로 묶인 짝도 함께 지운다 (명세 4장)."""
    change = _get(db, change_id, lock=True)
    targets = [change]
    if change.swap_pair_id is not None:
        targets = list(
            db.scalars(
                select(Change)
                .where(Change.swap_pair_id == change.swap_pair_id)
                .order_by(Change.id)
                .with_for_update()
            )
        )
    for target in targets:
        remove(db, target, user_id)
    flush(db, commit=True)


def remove(db: Session, change: Change, user_id: int) -> None:
    """이력을 남기고 지운다. 커밋은 호출한 쪽에서."""
    before = ChangeRead.model_validate(change)
    db.delete(change)
    write_log(
        db, entity=ENTITY, entity_id=change.id, action="delete", user_id=user_id, before=before
    )
