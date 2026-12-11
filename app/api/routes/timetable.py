import datetime as dt
import math
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from redis.exceptions import RedisError
from sqlalchemy import func, select

from app.api.deps import DbDep
from app.core.config import get_settings
from app.core.redis import redis_client
from app.core.security import CurrentUser, get_current_user
from app.models.tables import Roster, RosterKind, Teacher, User
from app.schemas.timetable import TimetableRead
from app.services.timetable_read import TARGET_MODELS, Target, read_days

router = APIRouter(prefix="/timetable", tags=["timetable"])
WINDOW_MS = 60_000
RATE_LIMIT = """
local count = redis.call('INCR', KEYS[1])
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {count, ttl}
"""


def has_staff_session(request: Request) -> bool:
    try:
        get_current_user(request)
    except HTTPException as exc:
        if exc.status_code in (401, 403):
            return False
        raise
    return True


def limit_anonymous(request: Request) -> None:
    # Uvicorn sets request.client from proxy headers only for configured trusted peers.
    address = request.client.host if request.client else "unknown"
    try:
        count, ttl = redis_client.eval(RATE_LIMIT, 1, f"rate:timetable:{address}", WINDOW_MS)
    except RedisError as exc:
        raise HTTPException(503, "조회 요청 제한을 확인할 수 없습니다.") from exc
    if count > get_settings().rate_limit_ip_per_min:
        raise HTTPException(
            429,
            "시간표 조회 요청이 너무 많습니다.",
            headers={"Retry-After": str(max(1, math.ceil(ttl / 1000)))},
        )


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
    logged_in = has_staff_session(request)
    if not logged_in:
        limit_anonymous(request)
    start, end = date_range(week, day)
    if db.get(TARGET_MODELS[target], target_id) is None:
        raise HTTPException(404, "시간표 조회 대상을 찾을 수 없습니다.")
    return timetable_response(target, target_id, response, db, start, end, logged_in)


def timetable_response(
    target: Target,
    target_id: int,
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
            target_id,
            start,
            end,
            reveal_names=reveal_names,
            max_period=get_settings().max_period,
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
) -> TimetableRead:
    if "teacher" not in user.roles:
        raise HTTPException(403, "교사 계정으로 로그인해야 합니다.")
    teacher_ids = db.scalars(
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
    if not teacher_ids:
        raise HTTPException(403, "연결된 교사 정보가 없습니다.")
    if len(teacher_ids) > 1:
        raise HTTPException(409, "교사 명단에 중복 연결이 있습니다.")
    start, end = date_range(week, day)
    return timetable_response("teachers", teacher_ids[0], response, db, start, end, True)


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
