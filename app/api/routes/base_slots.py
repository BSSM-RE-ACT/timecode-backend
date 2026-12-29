from typing import Annotated, Any

from fastapi import APIRouter, Query, status

from app.api.deps import PUBLIC_LIMIT, DbDep, EditorDep
from app.schemas.base_slot import (
    BaseSlotCreate,
    BaseSlotRead,
    BaseSlotUpdate,
    PlanSaved,
    PlanWrite,
    RoomsSaved,
    RoomsWrite,
)
from app.schemas.common import Version
from app.schemas.issue import ConflictResponse
from app.services import base_rooms, term_plan
from app.services import base_slot as service

router = APIRouter(prefix="/base-slots", tags=["base-slots"])
CONFLICT: dict[int | str, dict[str, Any]] = {
    409: {"model": ConflictResponse, "description": "시간표 충돌 또는 동시 수정"}
}


@router.get("", response_model=list[BaseSlotRead], dependencies=PUBLIC_LIMIT)
def list_base_slots(
    db: DbDep,
    term_id: int | None = None,
    weekday: int | None = Query(None, ge=1, le=5),
    group_id: int | None = None,
    teacher_id: int | None = None,
) -> list[BaseSlotRead]:
    """기본 시간표 목록 (요일·교시 순). 비로그인 조회 가능."""
    return service.list_slots(
        db, term_id=term_id, weekday=weekday, group_id=group_id, teacher_id=teacher_id
    )


@router.get("/{slot_id}", response_model=BaseSlotRead, dependencies=PUBLIC_LIMIT)
def get_base_slot(slot_id: int, db: DbDep) -> BaseSlotRead:
    return service.get_slot(db, slot_id)


@router.post(
    "", response_model=BaseSlotRead, status_code=status.HTTP_201_CREATED, responses=CONFLICT
)
def create_base_slot(data: BaseSlotCreate, db: DbDep, user: EditorDep) -> BaseSlotRead:
    return service.create_slot(db, data, user.id)


@router.post(
    "/plan", response_model=PlanSaved, status_code=status.HTTP_201_CREATED, responses=CONFLICT
)
def save_plan(data: PlanWrite, db: DbDep, user: EditorDep) -> PlanSaved:
    """새 학기 시간표를 한 번에 저장한다. 고른 학급의 정규 수업만 바뀌고 방과후는 그대로다."""
    return term_plan.save_plan(db, data, user.id)


@router.post(
    "/rooms", response_model=RoomsSaved, status_code=status.HTTP_201_CREATED, responses=CONFLICT
)
def save_rooms(data: RoomsWrite, db: DbDep, user: EditorDep) -> RoomsSaved:
    """고른 칸의 교실만 그 날부터 매주 바꾼다. 교실이 겹치면 409."""
    return base_rooms.save_rooms(db, data, user.id)


@router.patch("/{slot_id}", response_model=BaseSlotRead, responses=CONFLICT)
def update_base_slot(
    slot_id: int, data: BaseSlotUpdate, db: DbDep, user: EditorDep
) -> BaseSlotRead:
    """version이 현재 값과 다르거나 앞으로의 시간표가 겹치면 409."""
    return service.update_slot(db, slot_id, data, user.id)


@router.delete("/{slot_id}", status_code=status.HTTP_204_NO_CONTENT, responses=CONFLICT)
def delete_base_slot(
    slot_id: int, db: DbDep, user: EditorDep, version: Annotated[Version | None, Query()] = None
) -> None:
    """보낸 version이 현재 값과 다르면 409."""
    service.delete_slot(db, slot_id, user.id, version)
