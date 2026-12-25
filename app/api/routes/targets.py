"""시간표를 볼 대상(반·선생님·교실) 선택 목록. 누구나 볼 수 있다."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select

from app.api.deps import DbDep, ViewerDep
from app.core.rate_limit import limit_anonymous
from app.models.tables import Group, Room, Teacher
from app.schemas.target import GroupItem, RoomItem, TeacherItem
from app.services.timetable_read import mask_teacher


def viewer_logged_in(request: Request, response: Response, viewer: ViewerDep) -> bool:
    """비로그인은 요청 수를 제한한다. 로그인 여부에 따라 이름이 달라 캐시하지 않는다."""
    if viewer is None:
        # 시간표 조회와 한도를 나눠 써서, 목록 때문에 시간표가 막히지 않게 한다
        limit_anonymous(request, "targets")
    response.headers["Cache-Control"] = "private, no-store"
    return viewer is not None


LoggedIn = Annotated[bool, Depends(viewer_logged_in)]

router = APIRouter(
    tags=["timetable"],
    responses={
        429: {
            "description": "비로그인 조회 한도 초과",
            "headers": {"Retry-After": {"schema": {"type": "integer"}}},
        },
        503: {"description": "요청 제한 저장소 사용 불가"},
    },
)


@router.get("/groups", dependencies=[Depends(viewer_logged_in)])
def groups(db: DbDep) -> list[GroupItem]:
    return [
        GroupItem(id=g.id, name=g.name, code=g.code, type=g.type, grade=g.grade)
        for g in db.scalars(select(Group).order_by(Group.grade, Group.code))
    ]


@router.get("/teachers")
def teachers(db: DbDep, logged_in: LoggedIn) -> list[TeacherItem]:
    items = [
        TeacherItem(id=id_, name=name if logged_in else mask_teacher(name), subjects=subjects or [])
        for id_, name, subjects in db.execute(select(Teacher.id, Teacher.name, Teacher.subjects))
    ]
    # 가린 뒤의 이름으로 정렬한다. 원래 이름 순서로 주면 가린 글자를 짐작할 수 있다
    return sorted(items, key=lambda item: (item.name, item.id))


@router.get("/rooms", dependencies=[Depends(viewer_logged_in)])
def rooms(db: DbDep) -> list[RoomItem]:
    return [
        RoomItem(id=r.id, name=r.name, is_special=r.is_special)
        for r in db.scalars(select(Room).order_by(Room.name))
    ]
