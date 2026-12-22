import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import DbDep, EditorDep, TermRangeDep
from app.schemas.board import BoardRead
from app.schemas.stats import HoursRead
from app.services.board import read_board
from app.services.common import InvalidError
from app.services.stats import teacher_hours

router = APIRouter(tags=["board"])


@router.get("/timetable/board")
def board(
    db: DbDep,
    user: EditorDep,
    week: Annotated[dt.date | None, Query(description="그 주 월요일. 비면 이번 주")] = None,
) -> BoardRead:
    """3단 보기용 한 주(월~금) 전체 시간표. 관리자만."""
    if week is None:
        today = dt.date.today()
        week = today - dt.timedelta(days=today.weekday())
    if week.weekday() != 0:
        raise InvalidError("week는 해당 주 월요일이어야 합니다")
    return read_board(db, week)


@router.get("/stats/hours")
def hours(db: DbDep, dates: TermRangeDep, user: EditorDep) -> HoursRead:
    """교사별 시수와 보강 횟수. 관리자만."""
    return teacher_hours(db, *dates)
