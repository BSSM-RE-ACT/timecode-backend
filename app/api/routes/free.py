import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import DbDep, StaffDep
from app.schemas.common import AnyPeriodNumber
from app.schemas.free import FreeRoomsRead, FreeTeachersRead
from app.services import free as service

router = APIRouter(prefix="/free", tags=["free"])

Day = Annotated[dt.date, Query(alias="date")]
Period = Annotated[AnyPeriodNumber | None, Query(description="비면 그날 모든 교시")]


@router.get("/teachers")
def free_teachers(
    db: DbDep, user: StaffDep, day: Day, period_number: Period = None
) -> FreeTeachersRead:
    """교시별 공강 교사. 출장 등 교사 단위 변경이 걸린 교사는 뺀다. 로그인한 교직원만."""
    return service.free_teachers(db, day, period_number)


@router.get("/rooms")
def free_rooms(db: DbDep, user: StaffDep, day: Day, period_number: Period = None) -> FreeRoomsRead:
    """교시별 빈 특별실. 로그인한 교직원만."""
    return service.free_rooms(db, day, period_number)
