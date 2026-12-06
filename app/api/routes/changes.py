import datetime as dt

from fastapi import APIRouter, status

from app.api.deps import DbDep, EditorDep
from app.models.tables import ChangeType
from app.schemas.change import ChangeCreate, ChangeRead, ChangeUpdate
from app.services import change as service

router = APIRouter(prefix="/changes", tags=["changes"])


@router.get("", response_model=list[ChangeRead])
def list_changes(
    db: DbDep,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    group_id: int | None = None,
    teacher_id: int | None = None,
    type: ChangeType | None = None,
) -> list[ChangeRead]:
    """변경 목록 (날짜·교시 순). 비로그인 조회 가능."""
    return service.list_changes(
        db,
        date_from=date_from,
        date_to=date_to,
        group_id=group_id,
        teacher_id=teacher_id,
        type=type,
    )


@router.get("/{change_id}", response_model=ChangeRead)
def get_change(change_id: int, db: DbDep) -> ChangeRead:
    return service.get_change(db, change_id)


@router.post("", response_model=ChangeRead, status_code=status.HTTP_201_CREATED)
def create_change(data: ChangeCreate, db: DbDep, user: EditorDep) -> ChangeRead:
    return service.create_change(db, data, user.id)


@router.patch("/{change_id}", response_model=ChangeRead)
def update_change(change_id: int, data: ChangeUpdate, db: DbDep, user: EditorDep) -> ChangeRead:
    """version이 현재 값과 다르면 409."""
    return service.update_change(db, change_id, data, user.id)


@router.delete("/{change_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_change(change_id: int, db: DbDep, user: EditorDep) -> None:
    service.delete_change(db, change_id, user.id)
