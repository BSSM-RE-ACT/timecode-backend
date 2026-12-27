"""방과후 강좌 편성과 묶음 단위 변경 (명세 14장)."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query, status

from app.api.deps import DbDep, EditorDep
from app.api.routes.targets import LoggedIn
from app.api.routes.timetable import ERRORS, Week, date_range
from app.schemas.afterschool import (
    BlockChangeCreate,
    BlockChangeUpdate,
    CourseRead,
    CourseUpdate,
    CourseWrite,
)
from app.schemas.change import ChangeBatchRead, ChangeRead, ChangeValidation
from app.schemas.issue import ConflictResponse
from app.services import afterschool as service
from app.services.common import InvalidError
from app.services.timetable_read import mask_teacher

router = APIRouter(prefix="/afterschool", tags=["afterschool"])
CONFLICT: dict[int | str, dict[str, Any]] = {
    409: {"model": ConflictResponse, "description": "교사·교실 충돌 또는 동시 수정"}
}


@router.get("/courses", responses={429: ERRORS[429], 503: ERRORS[503]})
def list_courses(
    db: DbDep,
    logged_in: LoggedIn,
    week: Week = None,
    term_id: Annotated[int | None, Query(description="주 대신 학기 전체를 볼 때")] = None,
) -> list[CourseRead]:
    """그 주(비면 이번 주)에 열리는 강좌와 시간. 변경은 시간표 조회에서 본다."""
    show = str if logged_in else mask_teacher
    if term_id is not None:
        if week is not None:
            raise InvalidError("week와 term_id는 함께 사용할 수 없습니다")
        return service.list_courses(db, term_id=term_id, show=show)
    return service.week_courses(db, date_range(week, None)[0], show=show)


@router.post(
    "/courses", status_code=status.HTTP_201_CREATED, response_model=CourseRead, responses=CONFLICT
)
def create_course(data: CourseWrite, db: DbDep, user: EditorDep) -> CourseRead:
    """강좌와 요일·시간을 한꺼번에 등록. 같은 이름의 과목이 없으면 함께 만든다."""
    return service.create_course(db, data, user.id)


@router.put("/courses/{course_id}", response_model=CourseRead, responses=CONFLICT)
def update_course(course_id: int, data: CourseUpdate, db: DbDep, user: EditorDep) -> CourseRead:
    """그 학기의 강좌를 보낸 내용으로 통째로 바꾼다."""
    return service.update_course(db, course_id, data, user.id)


@router.delete("/courses/{course_id}", status_code=status.HTTP_204_NO_CONTENT, responses=CONFLICT)
def delete_course(
    course_id: int,
    db: DbDep,
    user: EditorDep,
    term_id: int,
    revision: Annotated[str, Query(description="조회한 값. 그사이 바뀌었으면 409")],
) -> None:
    """그 학기의 시간과 변경을 모두 지운다."""
    service.delete_course(db, course_id, term_id, revision, user.id)


@router.post(
    "/changes",
    status_code=status.HTTP_201_CREATED,
    response_model=ChangeBatchRead,
    responses=CONFLICT,
)
def create_change(data: BlockChangeCreate, db: DbDep, user: EditorDep) -> ChangeBatchRead:
    """휴강·보강·교실변경을 두 교시에 함께 등록. 지울 때는 DELETE /changes/{id}로 둘 다 지워진다."""
    return service.create_change(db, data, user.id)


@router.post("/changes/validate", response_model=ChangeValidation)
def validate_change(data: BlockChangeCreate, db: DbDep, user: EditorDep) -> ChangeValidation:
    """저장하지 않고 충돌·경고만 미리 확인."""
    return service.validate_change(db, data, user.id)


@router.put("/changes/{pair_id}", response_model=list[ChangeRead], responses=CONFLICT)
def update_change(
    pair_id: uuid.UUID, data: BlockChangeUpdate, db: DbDep, user: EditorDep
) -> list[ChangeRead]:
    """pair_id는 변경의 swap_pair_id."""
    return service.update_change(db, pair_id, data, user.id)
