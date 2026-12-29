"""교직원 한 화면 — /api/admin/staff. 명단은 관리자, 권한 지정은 최고 관리자만."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import DbDep, EditorDep
from app.api.routes.master import CONFLICT, private
from app.core.security import CurrentUser, require_role
from app.schemas.staff import LevelWrite, StaffEdit, StaffRead, StaffVersions, StaffWrite
from app.services import staff as service

router = APIRouter(prefix="/admin/staff", tags=["master"], dependencies=[Depends(private)])
SuperAdmin = Annotated[CurrentUser, Depends(require_role("super_admin", admin_session=True))]
options: dict[str, Any] = {"responses": CONFLICT}


@router.get("")
def list_staff(db: DbDep, _: EditorDep) -> list[StaffRead]:
    return service.list_staff(db)


@router.post("", status_code=status.HTTP_201_CREATED, **options)
def create_staff(data: StaffWrite, db: DbDep, user: EditorDep) -> StaffRead:
    return service.save(db, None, data, user)


@router.put("/{key}", **options)
def update_staff(key: str, data: StaffEdit, db: DbDep, user: EditorDep) -> StaffRead:
    """통째로 교체한다. 이메일을 비우면 명단에서 빠져 로그인할 수 없다."""
    return service.save(db, key, data, user)


@router.delete("/{key}", status_code=status.HTTP_204_NO_CONTENT, **options)
def delete_staff(
    key: str, versions: Annotated[StaffVersions, Query()], db: DbDep, user: EditorDep
) -> None:
    service.delete(db, key, versions, user)


@router.put("/{roster_id}/level", **options)
def set_level(roster_id: int, data: LevelWrite, db: DbDep, user: SuperAdmin) -> StaffRead:
    """첫 로그인 전에도 지정할 수 있다."""
    return service.set_level(db, roster_id, data.level, user)
