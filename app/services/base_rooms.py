"""기본 시간표의 교실만 바꾸기 — 고른 날부터 매주 적용하고 지난 시간표는 그대로 둔다.

여러 칸이 한꺼번에 바뀌므로 새 학기 시간표처럼 묶음(ImportBatch)으로 남겨 한 번에 되돌린다.
"""

import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.periods import is_afterschool
from app.models.tables import BaseSlot, ImportBatch, Room, Term, WriteSource
from app.schemas.base_slot import BaseSlotRead, RoomsSaved, RoomsWrite
from app.services.base_slot import ENTITY, set_links, to_read
from app.services.common import ConflictError, InvalidError, NotFoundError, flush, write_log
from app.services.guard import compare, lock_base, reject, slot_days, split, take

SHEET = "교실 변경"


def _open(db: Session, data: RoomsWrite) -> list[tuple[BaseSlot, int | None]]:
    """바꿀 칸을 잠그고 (칸, 새 교실)로. 교실이 그대로인 칸은 뺀다."""
    if data.effective_from < dt.date.today():
        raise InvalidError("지난 날짜부터는 바꿀 수 없습니다")
    wanted = {s.id: s for s in data.slots}
    if len(wanted) != len(data.slots):
        raise InvalidError("같은 칸이 두 번 들어 있습니다")
    rooms = {s.room_id for s in data.slots if s.room_id is not None}
    if rooms - set(db.scalars(select(Room.id).where(Room.id.in_(rooms)))):
        raise NotFoundError("교실을 찾을 수 없습니다")

    q = select(BaseSlot).where(BaseSlot.id.in_(wanted)).order_by(BaseSlot.id).with_for_update()
    slots = db.scalars(q.execution_options(populate_existing=True)).all()
    if len(slots) != len(wanted) or any(s.version != wanted[s.id].version for s in slots):
        raise ConflictError("그사이 기본 시간표가 바뀌었습니다. 다시 확인하고 저장하세요")
    if any(is_afterschool(s.period_number) for s in slots):
        raise InvalidError("방과후 강좌는 방과후 화면에서 수정하세요")
    ends = {t.id: t.end_date for t in db.scalars(select(Term))}
    if any(
        min(s.effective_to or dt.date.max, ends[s.term_id]) < data.effective_from for s in slots
    ):
        raise InvalidError("이미 끝난 수업은 바꿀 수 없습니다")
    return [(s, wanted[s.id].room_id) for s in slots if s.room_id != wanted[s.id].room_id]


def _move(
    db: Session, slot: BaseSlot, before: BaseSlotRead, room: int | None, start: dt.date
) -> BaseSlot | None:
    """start 전부터 쓰던 칸은 전날까지로 끝내고 새 칸을 만든다. 아직 시작하지 않았으면 고쳐 쓴다."""
    slot.version += 1
    if slot.effective_from >= start:
        slot.room_id = room
        return None
    slot.effective_to = start - dt.timedelta(days=1)
    new = BaseSlot(
        term_id=slot.term_id,
        weekday=slot.weekday,
        period_number=slot.period_number,
        subject_id=slot.subject_id,
        room_id=room,
        effective_from=start,
        effective_to=before.effective_to,
    )
    db.add(new)
    flush(db)
    set_links(db, new.id, before.group_ids, before.teacher_ids)
    return new


def save_rooms(db: Session, data: RoomsWrite, user_id: int) -> RoomsSaved:
    lock_base(db)
    targets = _open(db, data)
    if not targets:
        raise InvalidError("바뀐 교실이 없습니다")
    slots = [s for s, _ in targets]
    old = to_read(db, slots)
    days = {d for d in slot_days(db, old) if d >= data.effective_from}
    snapshot = take(db, days)
    created = [
        new
        for (slot, room), before in zip(targets, old, strict=True)
        if (new := _move(db, slot, before, room, data.effective_from)) is not None
    ]
    flush(db)
    conflicts, _ = split(db, compare(snapshot, take(db, days), locks=False))
    reject(db, conflicts)

    batch = ImportBatch(
        user_id=user_id,
        source=WriteSource.web,
        sheets=[SHEET],
        row_counts={SHEET: len(targets)},
        committed_at=dt.datetime.now(dt.UTC),
    )
    db.add(batch)
    flush(db)
    batch_id = batch.id
    # 되돌릴 때는 거꾸로 하므로 새 칸을 지운 뒤 옛 칸이 살아난다
    logs = [("update", b, a) for b, a in zip(old, to_read(db, slots), strict=True)]
    logs += [("create", None, a) for a in to_read(db, created)]  # type: ignore[list-item]
    for action, before_read, after in logs:
        write_log(
            db,
            entity=ENTITY,
            entity_id=after.id,
            action=action,
            user_id=user_id,
            before=before_read,
            after=after,
            batch_id=batch_id,
        )
    flush(db, commit=True)
    return RoomsSaved(batch_id=batch_id, changed=len(targets))
