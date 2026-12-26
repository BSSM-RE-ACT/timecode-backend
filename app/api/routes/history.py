"""변경 이력·되돌리기·칸 고정 (명세 6장 /admin)."""

import datetime as dt
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, status

from app.api.deps import DbDep, EditorDep
from app.models.tables import WriteSource
from app.schemas.history import ImportBatchRead, LockCreate, LockRead, LogRead
from app.schemas.issue import ConflictResponse
from app.services import history as service
from app.services import lock as locks

router = APIRouter(prefix="/admin", tags=["admin history"])
CONFLICT: dict[int | str, dict[str, Any]] = {
    409: {"model": ConflictResponse, "description": "그 뒤에 수정됐거나 시간표가 충돌"}
}
Entity = Literal["change", "base_slot", "slot_lock", "holiday", "day_schedule"]


@router.get("/logs")
def list_logs(
    db: DbDep,
    user: EditorDep,
    date_from: Annotated[dt.date | None, Query(description="기록한 날짜 (한국 시간)")] = None,
    date_to: dt.date | None = None,
    entity: Entity | None = None,
    source: WriteSource | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[LogRead]:
    """최신순. 엑셀 업로드로 생긴 것은 빠진다 (GET /admin/import에 묶음으로 나온다)."""
    return service.list_logs(
        db,
        date_from=date_from,
        date_to=date_to,
        entity=entity,
        source=source,
        offset=offset,
        limit=limit,
    )


@router.post("/logs/{log_id}/revert", status_code=status.HTTP_204_NO_CONTENT, responses=CONFLICT)
def revert_log(log_id: int, db: DbDep, user: EditorDep) -> None:
    """이력 한 건을 되돌린다. 교체는 짝까지, 방과후 강좌는 한 번에 저장한 것까지 함께."""
    service.revert_log(db, log_id, user.id)


@router.get("/import")
def list_imports(db: DbDep, user: EditorDep) -> list[ImportBatchRead]:
    """저장까지 끝난 엑셀 업로드. 최근 100건."""
    return service.list_batches(db)


@router.post(
    "/import/{batch_id}/revert", status_code=status.HTTP_204_NO_CONTENT, responses=CONFLICT
)
def revert_import(batch_id: int, db: DbDep, user: EditorDep) -> None:
    """업로드 한 번을 통째로 되돌린다. 그 뒤에 수정된 항목이 있으면 409."""
    service.revert_batch(db, batch_id, user.id)


@router.post("/undo", status_code=status.HTTP_204_NO_CONTENT, responses=CONFLICT)
def undo(db: DbDep, user: EditorDep) -> None:
    """내가 최근 12시간 안에 한 마지막 작업을 취소. 업로드는 실행 취소 대상이 아니다."""
    service.step(db, user.id, undo=True)


@router.post("/redo", status_code=status.HTTP_204_NO_CONTENT, responses=CONFLICT)
def redo(db: DbDep, user: EditorDep) -> None:
    """취소한 작업을 다시 실행. 그 사이 새 작업을 했으면 409."""
    service.step(db, user.id, undo=False)


@router.get("/locks")
def list_locks(db: DbDep, user: EditorDep) -> list[LockRead]:
    return locks.list_locks(db)


@router.post("/locks", status_code=status.HTTP_201_CREATED)
def create_lock(data: LockCreate, db: DbDep, user: EditorDep) -> LockRead:
    """칸 고정. 고정한 칸은 교체·변경할 수 없다."""
    return locks.create_lock(db, data, user.id)


@router.delete("/locks/{lock_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_lock(lock_id: int, db: DbDep, user: EditorDep) -> None:
    locks.delete_lock(db, lock_id, user.id)
