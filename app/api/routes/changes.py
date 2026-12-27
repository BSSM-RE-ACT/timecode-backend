import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Query, status

from app.api.deps import PUBLIC_LIMIT, DbDep, EditorDep, ViewerDep
from app.models.tables import ChangeType
from app.schemas.change import (
    CandidateQuery,
    CellSwap,
    ChangeBatch,
    ChangeBatchRead,
    ChangeCreate,
    ChangeDeleted,
    ChangeRead,
    ChangeUpdate,
    ChangeValidation,
    SwapBatch,
    SwapCandidates,
)
from app.schemas.common import Version
from app.schemas.issue import ConflictResponse
from app.services import change as service
from app.services import swap as swaps

router = APIRouter(prefix="/changes", tags=["changes"])
CONFLICT: dict[int | str, dict[str, Any]] = {
    409: {"model": ConflictResponse, "description": "시간표 충돌 또는 동시 수정"}
}


def _hide_memo(change: ChangeRead) -> ChangeRead:
    """메모에는 교사 실명이 들어갈 수 있어 비로그인 응답에서 뺀다."""
    return change.model_copy(update={"memo": None})


@router.get("", response_model=list[ChangeRead], dependencies=PUBLIC_LIMIT)
def list_changes(
    db: DbDep,
    viewer: ViewerDep,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    group_id: int | None = None,
    groups: Annotated[
        str | None,
        Query(
            description="그룹 id를 쉼표로 (예: 1,12). 그 그룹들의 시간표에 걸리는 변경만 "
            "(전교·교사 단위 포함). 미확인 변경 배지용",
            pattern=r"^\d{1,9}(,\d{1,9}){0,49}$",
        ),
    ] = None,
    teacher_id: int | None = None,
    type: ChangeType | None = None,
    since: Annotated[
        dt.datetime | None,
        Query(description="이 시각 이후 등록·수정된 것만. 시간대가 없으면 한국 시간"),
    ] = None,
) -> list[ChangeRead]:
    """변경 목록 (날짜·교시 순). 비로그인 조회 가능 (memo 제외)."""
    changes = service.list_changes(
        db,
        date_from=date_from,
        date_to=date_to,
        group_id=group_id,
        groups=map(int, groups.split(",")) if groups else (),
        teacher_id=teacher_id,
        type=type,
        since=since,
    )
    return changes if viewer else [_hide_memo(c) for c in changes]


@router.get("/deleted", dependencies=PUBLIC_LIMIT)
def list_deleted(
    db: DbDep,
    since: Annotated[
        dt.datetime, Query(description="이 시각 이후 지워진 것. 시간대가 없으면 한국 시간")
    ],
) -> list[ChangeDeleted]:
    """지워진 변경의 id (삭제 시각 순). /changes?since= 와 같이 불러 동기화한다."""
    return service.list_deleted(db, since)


@router.get("/swap-candidates")
def swap_candidates(
    db: DbDep,
    user: EditorDep,
    cell: Annotated[CandidateQuery, Query()],
) -> SwapCandidates:
    """같은 학급에서 고른 수업과 바꿀 수 있는 그 주의 칸과 2단계 연쇄 교체."""
    return swaps.find_candidates(db, cell, cell.week)


@router.get("/{change_id}", response_model=ChangeRead, dependencies=PUBLIC_LIMIT)
def get_change(change_id: int, db: DbDep, viewer: ViewerDep) -> ChangeRead:
    change = service.get_change(db, change_id)
    return change if viewer else _hide_memo(change)


@router.post("", response_model=ChangeRead, status_code=status.HTTP_201_CREATED, responses=CONFLICT)
def create_change(data: ChangeCreate, db: DbDep, user: EditorDep) -> ChangeRead:
    """교사·교실·반이 겹치거나 고정된 칸이면 409."""
    return service.create_change(db, data, user.id)


@router.post(
    "/batch",
    response_model=ChangeBatchRead,
    status_code=status.HTTP_201_CREATED,
    responses=CONFLICT,
)
def create_changes(data: ChangeBatch, db: DbDep, user: EditorDep) -> ChangeBatchRead:
    """여러 건을 한꺼번에 등록 (교체 2건 등). 하나라도 충돌하면 전부 취소."""
    return service.create_changes(db, data.changes, user.id)


@router.post(
    "/swap",
    response_model=ChangeBatchRead,
    status_code=status.HTTP_201_CREATED,
    responses=CONFLICT,
)
def swap(data: CellSwap, db: DbDep, user: EditorDep) -> ChangeBatchRead:
    """드래그 교체. 두 칸의 수업을 맞바꾸거나, 빈 칸이면 옮긴다. 하나를 지우면 짝도 지워진다."""
    return swaps.swap_cells(db, data.source, data.target, data.memo, user.id)


@router.post(
    "/swap-batch",
    response_model=ChangeBatchRead,
    status_code=status.HTTP_201_CREATED,
    responses=CONFLICT,
)
def swap_batch(data: SwapBatch, db: DbDep, user: EditorDep) -> ChangeBatchRead:
    """여러 교체를 한 번에 저장. 하나라도 안 되면 전부 취소하고, 실행 취소도 한 번에 된다."""
    return swaps.swap_batch(db, data.swaps, data.memo, user.id)


@router.post("/validate", response_model=ChangeValidation)
def validate_changes(data: ChangeBatch, db: DbDep, user: EditorDep) -> ChangeValidation:
    """저장하지 않고 충돌·경고만 미리 확인."""
    return service.validate_changes(db, data.changes, user.id)


@router.patch("/{change_id}", response_model=ChangeRead, responses=CONFLICT)
def update_change(change_id: int, data: ChangeUpdate, db: DbDep, user: EditorDep) -> ChangeRead:
    """version이 현재 값과 다르거나 시간표가 충돌하면 409."""
    return service.update_change(db, change_id, data, user.id)


@router.delete("/{change_id}", status_code=status.HTTP_204_NO_CONTENT, responses=CONFLICT)
def delete_change(
    change_id: int, db: DbDep, user: EditorDep, version: Annotated[Version | None, Query()] = None
) -> None:
    """묶인 짝도 함께 지운다. 지운 뒤에 시간표가 겹치거나, 보낸 version이 현재 값과 다르면 409."""
    service.delete_change(db, change_id, user.id, version)
