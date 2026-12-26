"""칸 고정(SlotLock). 고정된 칸은 변경을 등록·수정·삭제하거나 되돌려서 바꿀 수 없다."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import SlotLock
from app.schemas.history import LockCreate, LockRead
from app.services.common import NotFoundError, begin_op, flush, write_log
from app.services.guard import lock_base

ENTITY = "slot_lock"


def list_locks(db: Session) -> list[LockRead]:
    return [LockRead.model_validate(x) for x in db.scalars(select(SlotLock).order_by(SlotLock.id))]


def create_lock(db: Session, data: LockCreate, user_id: int) -> LockRead:
    lock_base(db)
    lock = SlotLock(**data.model_dump(), created_by=user_id)
    db.add(lock)
    flush(db)
    after = LockRead.model_validate(lock)
    begin_op(db, user_id)
    write_log(db, entity=ENTITY, entity_id=lock.id, action="create", user_id=user_id, after=after)
    flush(db, commit=True)
    return after


def delete_lock(db: Session, lock_id: int, user_id: int) -> None:
    lock_base(db)
    lock = db.get(SlotLock, lock_id, populate_existing=True)
    if lock is None:
        raise NotFoundError("이미 지워졌거나 없는 항목입니다")
    before = LockRead.model_validate(lock)
    begin_op(db, user_id)
    db.delete(lock)
    write_log(db, entity=ENTITY, entity_id=lock_id, action="delete", user_id=user_id, before=before)
    flush(db, commit=True)
