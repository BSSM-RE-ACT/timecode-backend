import datetime as dt
from collections.abc import Collection
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import DbDep, get_viewer
from app.core.periods import LAST_PERIOD
from app.core.rate_limit import limit_anonymous
from app.core.security import CurrentUser, get_current_user
from app.models.tables import Group, GroupType, Roster, RosterKind, Teacher, User
from app.schemas.timetable import MyTimetableRead, NamedItem, TimetableRead
from app.services.timetable_read import TARGET_MODELS, Target, read_days

router = APIRouter(prefix="/timetable", tags=["timetable"])


def date_range(week: dt.date | None, day: dt.date | None) -> tuple[dt.date, dt.date]:
    if day is not None:
        if week is not None:
            raise HTTPException(422, "week와 date는 함께 사용할 수 없습니다.")
        return day, day
    start = week or dt.datetime.now(ZoneInfo("Asia/Seoul")).date()
    if week is not None and week.weekday() != 0:
        raise HTTPException(422, "week는 해당 주 월요일이어야 합니다.")
    start -= dt.timedelta(days=start.weekday())
    try:
        return start, start + dt.timedelta(days=6)
    except OverflowError as exc:
        raise HTTPException(422, "조회할 수 있는 날짜 범위를 벗어났습니다.") from exc


def get_timetable(
    target: Target,
    target_id: int,
    request: Request,
    response: Response,
    db: DbDep,
    week: dt.date | None,
    day: dt.date | None,
) -> TimetableRead:
    logged_in = get_viewer(request) is not None
    if not logged_in:
        limit_anonymous(request, "timetable")
    start, end = date_range(week, day)
    if db.get(TARGET_MODELS[target], target_id) is None:
        raise HTTPException(404, "시간표 조회 대상을 찾을 수 없습니다.")
    return timetable_response(target, [target_id], response, db, start, end, logged_in)


def own_teacher_ids(db: Session, user: CurrentUser) -> list[int]:
    """로그인한 교사 본인의 기록. 명단에 중복 연결돼 있으면 2개까지 나온다."""
    return list(
        db.scalars(
            select(Teacher.id)
            .join(Roster, Teacher.roster_id == Roster.id)
            .join(User, User.roster_id == Roster.id)
            .where(
                User.id == user.id,
                func.lower(Roster.email) == user.email,
                Roster.kind == RosterKind.teacher,
            )
            .limit(2)
        ).all()
    )


def homeroom_of(db: Session, teacher_id: int) -> NamedItem | None:
    row = db.execute(
        select(Group.id, Group.name)
        .where(Group.homeroom_teacher_id == teacher_id, Group.type == GroupType.class_)
        .order_by(Group.id)
        .limit(1)
    ).first()
    return NamedItem(id=row.id, name=row.name) if row else None


def timetable_response(
    target: Target,
    target_ids: Collection[int],
    response: Response,
    db: DbDep,
    start: dt.date,
    end: dt.date,
    reveal_names: bool,
) -> TimetableRead:
    response.headers["Cache-Control"] = "private, no-store"
    return TimetableRead(
        start_date=start,
        end_date=end,
        days=read_days(
            db,
            target,
            target_ids,
            start,
            end,
            reveal_names=reveal_names,
            last_period=LAST_PERIOD,
        ),
    )


TargetId = Annotated[int, Path(ge=1)]
Week = Annotated[dt.date | None, Query(description="조회할 주의 월요일")]
Day = Annotated[dt.date | None, Query(alias="date", description="하루치 조회 날짜")]
ERRORS = {
    404: {"description": "조회 대상 없음"},
    429: {
        "description": "비로그인 조회 한도 초과",
        "headers": {"Retry-After": {"schema": {"type": "integer"}}},
    },
    503: {"description": "요청 제한 저장소 사용 불가"},
}


@router.get(
    "/me",
    responses={
        401: {"description": "교직원 로그인 필요"},
        403: {"description": "연결된 교사 계정 없음"},
        409: {"description": "명단에 교사 기록이 중복 연결됨"},
    },
)
def my_timetable(
    response: Response,
    db: DbDep,
    user: Annotated[CurrentUser, Depends(get_current_user)],
    week: Week = None,
    day: Day = None,
) -> MyTimetableRead:
    if "teacher" not in user.roles:
        raise HTTPException(403, "교사 계정으로 로그인해야 합니다.")
    teacher_ids = own_teacher_ids(db, user)
    if not teacher_ids:
        raise HTTPException(403, "연결된 교사 정보가 없습니다.")
    if len(teacher_ids) > 1:
        raise HTTPException(409, "교사 명단에 중복 연결이 있습니다.")
    start, end = date_range(week, day)
    lessons = timetable_response("teachers", teacher_ids, response, db, start, end, True)
    return MyTimetableRead(**dict(lessons), homeroom=homeroom_of(db, teacher_ids[0]))


@router.get("/custom", responses={429: ERRORS[429], 503: ERRORS[503]})
def custom(
    request: Request,
    response: Response,
    db: DbDep,
    groups: Annotated[
        list[TargetId],
        Query(min_length=1, max_length=20, description="내 반과 고른 방과후 강좌의 id"),
    ],
    week: Week = None,
    day: Day = None,
) -> TimetableRead:
    """여러 그룹을 한 시간표로 합친다. 없는 id는 건너뛴다 (강좌가 지워졌을 수 있다)."""
    logged_in = get_viewer(request) is not None
    if not logged_in:
        limit_anonymous(request, "timetable")
    start, end = date_range(week, day)
    return timetable_response("groups", groups, response, db, start, end, logged_in)


@router.get("/groups/{id}", responses=ERRORS)
def group(
    id: TargetId,
    request: Request,
    response: Response,
    db: DbDep,
    week: Week = None,
    day: Day = None,
) -> TimetableRead:
    return get_timetable("groups", id, request, response, db, week, day)


@router.get("/teachers/{id}", responses=ERRORS)
def teacher(
    id: TargetId,
    request: Request,
    response: Response,
    db: DbDep,
    week: Week = None,
    day: Day = None,
) -> TimetableRead:
    return get_timetable("teachers", id, request, response, db, week, day)


@router.get("/rooms/{id}", responses=ERRORS)
def room(
    id: TargetId,
    request: Request,
    response: Response,
    db: DbDep,
    week: Week = None,
    day: Day = None,
) -> TimetableRead:
    return get_timetable("rooms", id, request, response, db, week, day)
