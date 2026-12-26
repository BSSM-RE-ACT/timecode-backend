"""기준 데이터 CRUD — /api/admin/{terms,teachers,…}. 관리자만 쓴다."""

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import DbDep, EditorDep
from app.core.security import require_role
from app.schemas.common import Version
from app.services import master as service


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/admin",
    tags=["master"],
    dependencies=[
        Depends(require_role("admin", "super_admin", admin_session=True)),
        Depends(private),
    ],
)
CONFLICT: dict[int | str, dict[str, Any]] = {
    409: {"description": "동시 수정, 중복, 다른 데이터가 쓰는 중, 또는 시간표 충돌"}
}


def add_routes(name: str, r: service.Resource) -> None:
    key_type: Any = dt.date if r.by_day else int
    Create: Any = r.write
    Edit: Any = r.patch
    options: dict[str, Any] = {"responses": CONFLICT}

    def list_items(db: DbDep) -> Any:
        return service.list_all(db, r)

    def create_item(data: Create, db: DbDep, user: EditorDep) -> Any:
        return service.create(db, r, data, user.id)

    def update_item(key: key_type, data: Edit, db: DbDep, user: EditorDep) -> Any:
        return service.edit(db, r, key, data, user.id)

    def delete_item(
        key: key_type,
        db: DbDep,
        user: EditorDep,
        version: Annotated[Version | None, Query()] = None,
    ) -> None:
        service.remove(db, r, key, version, user.id)

    item = f"/{name}/{{key}}"
    router.get(f"/{name}", response_model=list[r.read])(list_items)
    router.post(f"/{name}", response_model=r.read, status_code=status.HTTP_201_CREATED, **options)(
        create_item
    )
    router.patch(item, response_model=r.read, **options)(update_item)
    router.delete(item, status_code=status.HTTP_204_NO_CONTENT, **options)(delete_item)


for name, resource in service.RESOURCES.items():
    add_routes(name, resource)
