"""변경 이력과 되돌리기 — 실행 취소·다시 실행, 이력 한 건, 엑셀 업로드 묶음."""

import datetime as dt
from collections import defaultdict
from collections.abc import Mapping, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.periods import is_afterschool
from app.models.tables import ChangeLog, ImportBatch, UndoStack, User, WriteSource
from app.schemas.base_slot import BaseSlotCreate
from app.schemas.history import ImportBatchRead, LogRead
from app.services.common import (
    ConflictError,
    NotFoundError,
    ServiceError,
    begin_op,
    flush,
    integrity_error,
    rollback,
)
from app.services.guard import compare, lock_base, lock_days, reject, slot_days, split, take
from app.services.restore import DAYS, StaleError, read_all, restore, same
from app.services.swap_unit import covered, linked, move_of
from app.services.workbook_import import lock_tables

ENTITIES = ("change", "base_slot", "slot_lock", "holiday", "day_schedule")
UNDO_WINDOW = dt.timedelta(hours=12)  # 며칠 전 일을 모르고 취소하지 않게, 오늘 한 일만
STALE = "그 뒤에 다시 수정된 항목이라 되돌릴 수 없습니다"


# ---------- 조회 ----------
def _midnight(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(), ZoneInfo(get_settings().tz))


def list_logs(
    db: Session,
    *,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    entity: str | None = None,
    source: WriteSource | None = None,
    offset: int = 0,
    limit: int = 50,
) -> list[LogRead]:
    """최신순. 엑셀 업로드로 생긴 이력은 업로드 목록에서 묶음으로 보여 준다."""
    q = (
        select(ChangeLog, User.name)
        .join(User, User.id == ChangeLog.user_id)
        .where(ChangeLog.batch_id.is_(None), ChangeLog.entity.in_(ENTITIES))
        .order_by(ChangeLog.created_at.desc(), ChangeLog.id.desc())
    )
    if date_from is not None:
        q = q.where(ChangeLog.created_at >= _midnight(date_from))
    if date_to is not None:
        q = q.where(ChangeLog.created_at < _midnight(date_to) + dt.timedelta(days=1))
    if entity is not None:
        q = q.where(ChangeLog.entity == entity)
    if source is not None:
        q = q.where(ChangeLog.source == source)
    rows = db.execute(q.offset(offset).limit(limit)).all()
    revertible = _revertible(db, [log for log, _ in rows])
    return [
        LogRead(
            id=log.id,
            entity=log.entity,
            entity_id=log.entity_id,
            action=log.action,
            before=log.before,
            after=log.after,
            user_id=log.user_id,
            user_name=name,
            source=log.source,
            created_at=log.created_at,
            can_revert=log.id in revertible,
        )
        for log, name in rows
    ]


def list_batches(db: Session, limit: int = 100) -> list[ImportBatchRead]:
    rows = db.execute(
        select(ImportBatch, User.name)
        .join(User, User.id == ImportBatch.user_id)
        .where(ImportBatch.committed_at.is_not(None))
        .order_by(ImportBatch.committed_at.desc(), ImportBatch.id.desc())
        .limit(limit)
    )
    return [
        ImportBatchRead(
            id=batch.id,
            user_name=name,
            source=batch.source,
            row_counts=batch.row_counts or {},
            committed_at=batch.committed_at,
            reverted_at=batch.reverted_at,
        )
        for batch, name in rows
    ]


# ---------- 같이 되돌릴 묶음 ----------
def _pair(log: ChangeLog) -> str | None:
    return (log.after or log.before or {}).get("swap_pair_id") if log.entity == "change" else None


def _covered(db: Session, units: Mapping[int, Sequence[ChangeLog]]) -> set[int]:
    """그 칸에 나중에 다른 변경이 걸려, 지우거나 되살리면 수업이 어긋나는 묶음."""
    moved = {
        key: {
            x.entity_id: x.after or x.before or {}
            for x in unit
            if _pair(x) and (x.before is None or x.after is None)
        }
        for key, unit in units.items()
    }
    return covered(db, moved)


def _is_course(log: ChangeLog) -> bool:
    """방과후 강좌 편성. 두 교시와 과목·강좌가 함께 저장돼 따로 되돌리면 어긋난다."""
    slot = log.after or log.before or {}
    return log.entity == "base_slot" and is_afterschool(slot.get("period_number", 0))


def _units(db: Session, logs: Sequence[ChangeLog]) -> dict[int, list[ChangeLog]]:
    """이력 id → 같이 되돌릴 이력들. 이어진 교체와 방과후 편성은 한 묶음이다."""
    ops = {log.op_id for log in logs if log.op_id is not None}
    # 작업 번호가 없던 때의 이력은 같은 트랜잭션(= 같은 시각)에 쓴 것을 묶는다
    times = {log.created_at for log in logs if log.op_id is None and _pair(log)}
    near = db.scalars(
        select(ChangeLog)
        .where(
            ChangeLog.op_id.in_(ops)
            | (ChangeLog.op_id.is_(None) & ChangeLog.created_at.in_(times)),
            ChangeLog.batch_id.is_(None),
        )
        .order_by(ChangeLog.id)
    ).all()
    by_op: dict[object, list[ChangeLog]] = defaultdict(list)
    for log in near:
        by_op[log.op_id or (log.created_at, log.user_id)].append(log)

    units = {}
    for log in logs:
        op = by_op.get(log.op_id or (log.created_at, log.user_id), [])
        pair = _pair(log)
        if _is_course(log) and log.op_id is not None:
            units[log.id] = op
        elif pair is not None:
            moves = [
                m for x in op if _pair(x) for s in (x.before, x.after) if s and (m := move_of(s))
            ]
            pairs = linked(pair, moves)
            units[log.id] = [x for x in op if _pair(x) in pairs]
        else:
            units[log.id] = [log]
    return units


def _revertible(db: Session, logs: Sequence[ChangeLog]) -> set[int]:
    """그 결과가 지금도 그대로인 이력. 지운 이력은 마지막으로 지운 것만 되살린다."""
    units = _units(db, logs)
    keys = {(x.entity, x.entity_id) for unit in units.values() for x in unit}
    current = read_all(db, keys)
    last_deleted = set(
        db.scalars(
            select(func.max(ChangeLog.id))
            .where(tuple_(ChangeLog.entity, ChangeLog.entity_id).in_(keys - current.keys()))
            .group_by(ChangeLog.entity, ChangeLog.entity_id)
        )
    )

    def is_current(log: ChangeLog) -> bool:
        if log.after is None:
            return log.id in last_deleted
        return same(log.entity, log.after, current.get((log.entity, log.entity_id)))

    whole = {id_: unit for id_, unit in units.items() if all(is_current(x) for x in unit)}
    return whole.keys() - _covered(db, whole)


# ---------- 되돌리기 ----------
def _lock_for(db: Session, logs: Sequence[ChangeLog]) -> set[dt.date]:
    """등록할 때와 같은 자물쇠를 잡고, 겹침을 확인할 날짜를 돌려준다."""
    snapshots = [(log.entity, x) for log in logs for x in (log.before, log.after) if x]
    days = {
        dt.date.fromisoformat(x["date"]) for entity, x in snapshots if entity in ("change", *DAYS)
    }
    if any(log.entity != "change" for log in logs):
        lock_base(db)
    lock_days(db, days)
    slots = [BaseSlotCreate.model_construct(**_slot(x)) for e, x in snapshots if e == "base_slot"]
    return days | slot_days(db, slots)


def _slot(snapshot: dict[str, object]) -> dict[str, object]:
    end = snapshot["effective_to"]
    return snapshot | {
        "effective_from": dt.date.fromisoformat(str(snapshot["effective_from"])),
        "effective_to": dt.date.fromisoformat(str(end)) if end else None,
    }


def _replay(
    db: Session, logs: Sequence[ChangeLog], days: set[dt.date], user_id: int, *, undo: bool
) -> None:
    """logs를 거꾸로 되돌리거나(undo) 차례로 다시 한다. 하나라도 안 되면 전부 취소."""
    snapshot = take(db, days)
    try:
        for log in reversed(logs) if undo else logs:
            old, new = (log.after, log.before) if undo else (log.before, log.after)
            restore(db, log.entity, log.entity_id, expected=old, target=new, user_id=user_id)
            db.flush()
    except IntegrityError as e:
        raise integrity_error(db, e) from e
    db.expire_all()  # 표를 직접 고쳤으니 다시 읽게 한다
    # 기본 시간표는 고정된 칸이어도 고칠 수 있다 (고정은 변경을 막는 것)
    locks = all(log.entity == "change" for log in logs)
    conflicts, _ = split(db, compare(snapshot, take(db, days), locks=locks))
    reject(db, conflicts)


def revert_log(db: Session, log_id: int, user_id: int) -> None:
    log = db.get(ChangeLog, log_id)
    if log is None or log.batch_id is not None or log.entity not in ENTITIES:
        raise NotFoundError("이력을 찾을 수 없습니다")
    unit = _units(db, [log])[log.id]
    days = _lock_for(db, unit)
    if log.id not in _revertible(db, [log]):
        raise ConflictError(STALE)
    begin_op(db, user_id)
    try:
        _replay(db, unit, days, user_id, undo=True)
    except StaleError as e:
        rollback(db)
        raise ConflictError(STALE) from e
    flush(db, commit=True)


def step(db: Session, user_id: int, *, undo: bool) -> None:
    """내가 가장 최근에 한 작업을 취소하거나, 취소한 작업을 다시 한다."""
    q = select(UndoStack).where(
        UndoStack.user_id == user_id,
        UndoStack.stacked,
        UndoStack.created_at > func.now() - UNDO_WINDOW,
    )
    if undo:
        q = q.where(UndoStack.undone_at.is_(None)).order_by(UndoStack.id.desc())
    else:
        q = q.where(UndoStack.undone_at.is_not(None)).order_by(UndoStack.id)
    op = db.scalar(q.limit(1))
    if op is None:
        raise ConflictError(
            "실행 취소할 작업이 없습니다" if undo else "다시 실행할 작업이 없습니다"
        )
    op_id = op.id
    logs = db.scalars(
        select(ChangeLog).where(ChangeLog.op_id == op_id).order_by(ChangeLog.id)
    ).all()
    days = _lock_for(db, logs)
    # 기다리는 동안 두 번 누른 요청이 먼저 처리했을 수 있다
    op = db.get(UndoStack, op_id, with_for_update=True, populate_existing=True)
    if op is None or not op.stacked or (op.undone_at is None) != undo:
        raise ConflictError("이미 처리된 요청입니다. 새로고침 후 다시 시도하세요")
    try:
        if _covered(db, {0: logs}):
            raise StaleError
        begin_op(db, user_id, stacked=False)
        _replay(db, logs, days, user_id, undo=undo)
    except StaleError as e:
        # 이 작업에 걸려 그 앞의 작업까지 취소하지 못하는 일이 없게 목록에서 뺀다
        rollback(db)
        stale = db.get_one(UndoStack, op_id, populate_existing=True)
        stale.stacked = False
        flush(db, commit=True)
        raise ConflictError(STALE) from e
    done = db.get_one(UndoStack, op_id, populate_existing=True)
    done.undone_at = dt.datetime.now(dt.UTC) if undo else None
    flush(db, commit=True)


def revert_batch(db: Session, batch_id: int, user_id: int) -> None:
    """업로드로 바뀐 것을 모두 올리기 전으로. 다른 곳에서 이미 쓰는 새 기준 데이터는 남겨 둔다."""
    lock_base(db)
    lock_tables(db)
    batch = db.get(ImportBatch, batch_id, with_for_update=True, populate_existing=True)
    if batch is None or batch.committed_at is None:
        raise NotFoundError("업로드 이력을 찾을 수 없습니다")
    if batch.reverted_at is not None:
        raise ConflictError("이미 되돌린 업로드입니다")
    logs = db.scalars(
        select(ChangeLog).where(ChangeLog.batch_id == batch_id).order_by(ChangeLog.id)
    ).all()
    stale = ConflictError(
        "업로드 뒤에 다시 수정된 항목이 있어 되돌릴 수 없습니다. "
        "나중에 한 업로드나 수정부터 되돌리세요"
    )
    source = batch.source
    # 그사이 비운 교실에 다른 반이 들어왔을 수 있다
    days = _lock_for(db, logs)
    snapshot = take(db, days)
    try:
        # 기준 데이터를 지우려면 그것을 쓰는 기본 시간표부터 없애야 한다 (이력 번호는 거꾸로다)
        for log in sorted(reversed(logs), key=lambda x: x.entity != "base_slot"):
            try:
                with db.begin_nested():
                    restore(
                        db,
                        log.entity,
                        log.entity_id,
                        expected=log.after,
                        target=log.before,
                        user_id=user_id,
                        source=source,
                        batch_id=batch_id,
                    )
            except IntegrityError as e:
                if log.before is None:
                    continue  # 업로드로 처음 생겼지만 그 뒤에 다른 데이터가 쓰고 있다
                raise integrity_error(db, e) from e
    except StaleError as e:
        rollback(db)
        raise stale from e
    except ServiceError:
        rollback(db)
        raise
    db.expire_all()
    conflicts, _ = split(db, compare(snapshot, take(db, days), locks=False))
    reject(db, conflicts)
    db.get_one(ImportBatch, batch_id).reverted_at = dt.datetime.now(dt.UTC)
    flush(db, commit=True)
