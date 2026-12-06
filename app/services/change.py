"""시간표 변경(Change) CRUD — 교체·보강·휴강·교실변경·행사."""

import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import Change, ChangeScope, ChangeType, WriteSource
from app.schemas.change import ChangeCreate, ChangeRead, ChangeUpdate
from app.services.common import ConflictError, InvalidError, NotFoundError, flush, write_log

ENTITY = "change"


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


def _get(db: Session, change_id: int, *, lock: bool = False) -> Change:
    change = db.get(Change, change_id, with_for_update=lock)
    if change is None:
        raise NotFoundError("변경 내역을 찾을 수 없습니다")
    return change


def list_changes(
    db: Session,
    *,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    group_id: int | None = None,
    teacher_id: int | None = None,
    type: ChangeType | None = None,
) -> list[ChangeRead]:
    q = select(Change).order_by(Change.date, Change.period_number.nulls_first(), Change.id)
    if date_from is not None:
        q = q.where(Change.date >= date_from)
    if date_to is not None:
        q = q.where(Change.date <= date_to)
    if group_id is not None:
        q = q.where(Change.group_id == group_id)
    if teacher_id is not None:
        q = q.where(Change.teacher_id == teacher_id)
    if type is not None:
        q = q.where(Change.type == type)
    return [ChangeRead.model_validate(c) for c in db.scalars(q)]


def get_change(db: Session, change_id: int) -> ChangeRead:
    return ChangeRead.model_validate(_get(db, change_id))


def create_change(db: Session, data: ChangeCreate, user_id: int) -> ChangeRead:
    change = Change(**data.model_dump(), created_by=user_id, source=WriteSource.web)
    _check(change)
    db.add(change)
    flush(db)
    after = ChangeRead.model_validate(change)
    write_log(db, entity=ENTITY, entity_id=change.id, action="create", user_id=user_id, after=after)
    flush(db, commit=True)
    return after


def update_change(db: Session, change_id: int, data: ChangeUpdate, user_id: int) -> ChangeRead:
    change = _get(db, change_id, lock=True)
    if change.version != data.version:
        raise ConflictError("다른 사람이 먼저 수정했습니다. 새로고침 후 다시 시도하세요")
    before = ChangeRead.model_validate(change)

    for key, value in data.model_dump(exclude_unset=True, exclude={"version"}).items():
        setattr(change, key, value)
    _check(change)
    change.version += 1
    flush(db)

    after = ChangeRead.model_validate(change)
    write_log(
        db,
        entity=ENTITY,
        entity_id=change.id,
        action="update",
        user_id=user_id,
        before=before,
        after=after,
    )
    flush(db, commit=True)
    return after


def delete_change(db: Session, change_id: int, user_id: int) -> None:
    change = _get(db, change_id, lock=True)
    before = ChangeRead.model_validate(change)
    db.delete(change)
    write_log(
        db, entity=ENTITY, entity_id=change_id, action="delete", user_id=user_id, before=before
    )
    flush(db, commit=True)
