import datetime as dt
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.api.deps import PUBLIC_LIMIT, DateRangeDep, DbDep, ViewerDep
from app.api.routes.timetable import ERRORS, get_timetable
from app.schemas.compare import CellDiff, TimetableCompare
from app.services import compare as service

router = APIRouter(prefix="/timetable", tags=["timetable"])


@router.get("/compare", dependencies=PUBLIC_LIMIT)
def compare(
    db: DbDep,
    dates: DateRangeDep,
    viewer: ViewerDep,
    group_id: int | None = None,
    teacher_id: int | None = None,
) -> list[CellDiff]:
    """기본 시간표와 달라진 칸만 (날짜·교시 순). 비로그인 조회 가능 (memo 제외).

    group_id를 주면 그 반에 속한 분반·이동수업까지 포함한다.
    """
    diffs = service.compare(db, *dates, group_id=group_id, teacher_id=teacher_id)
    return diffs if viewer else [d.model_copy(update={"memo": None}) for d in diffs]


Id = Annotated[int, Query(ge=1)]
Kind = Literal["groups", "teachers", "rooms"]


@router.get("/compare/pair", responses=ERRORS)
def compare_pair(
    db: DbDep,
    request: Request,
    response: Response,
    target: Annotated[Kind, Query(description="견줄 대상의 종류. 양쪽이 같다")],
    left_id: Id,
    left_week: Annotated[dt.date | None, Query(description="그 주 월요일. 비면 이번 주")] = None,
    right_id: Annotated[int | None, Query(ge=1, description="비면 left_id와 같은 대상")] = None,
    right_week: Annotated[dt.date | None, Query(description="비면 left_week와 같은 주")] = None,
) -> TimetableCompare:
    """두 대상(반·선생님·교실) 또는 두 주의 시간표를 나란히. 비로그인 조회 가능 (이름 가림)."""
    right_id = left_id if right_id is None else right_id
    right_week = left_week if right_week is None else right_week
    if (left_id, left_week) == (right_id, right_week):
        raise HTTPException(422, "서로 다른 대상이나 다른 주를 골라 주세요.")
    left = get_timetable(target, left_id, request, response, db, left_week, None)
    right = get_timetable(target, right_id, request, response, db, right_week, None)
    return TimetableCompare(
        left=left,
        right=right,
        different=service.different_slots(
            (target, left_id, left.days), (target, right_id, right.days)
        ),
    )
