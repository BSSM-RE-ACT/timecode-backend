from fastapi import APIRouter, Query, status

from app.api.deps import DbDep, EditorDep
from app.schemas.base_slot import BaseSlotCreate, BaseSlotRead, BaseSlotUpdate
from app.services import base_slot as service

router = APIRouter(prefix="/base-slots", tags=["base-slots"])


@router.get("", response_model=list[BaseSlotRead])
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


@router.get("/{slot_id}", response_model=BaseSlotRead)
def get_base_slot(slot_id: int, db: DbDep) -> BaseSlotRead:
    return service.get_slot(db, slot_id)


@router.post("", response_model=BaseSlotRead, status_code=status.HTTP_201_CREATED)
def create_base_slot(data: BaseSlotCreate, db: DbDep, user: EditorDep) -> BaseSlotRead:
    return service.create_slot(db, data, user.id)


@router.patch("/{slot_id}", response_model=BaseSlotRead)
def update_base_slot(
    slot_id: int, data: BaseSlotUpdate, db: DbDep, user: EditorDep
) -> BaseSlotRead:
    """version이 현재 값과 다르면 409."""
    return service.update_slot(db, slot_id, data, user.id)


@router.delete("/{slot_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_base_slot(slot_id: int, db: DbDep, user: EditorDep) -> None:
    service.delete_slot(db, slot_id, user.id)
