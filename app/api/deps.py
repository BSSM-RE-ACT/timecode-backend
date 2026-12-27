import datetime as dt
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.api.routes.auth import ACCESS_COOKIE, request_cookie
from app.core.db import get_db
from app.core.rate_limit import limit_anonymous
from app.core.security import CurrentUser, get_admin_user, get_current_user, require_role
from app.services.common import InvalidError

DbDep = Annotated[Session, Depends(get_db)]
# 시간표 쓰기 권한
EditorDep = Annotated[
    CurrentUser, Depends(require_role("admin", "super_admin", admin_session=True))
]


def get_viewer(request: Request) -> CurrentUser | None:
    """누구나 볼 수 있는 조회용. 교직원·관리자 세션이 둘 다 없으면 None."""
    sessions = [get_current_user]
    if request_cookie(request, ACCESS_COOKIE, "admin"):
        sessions.append(get_admin_user)
    for authenticate in sessions:
        try:
            return authenticate(request)
        except HTTPException as e:
            if e.status_code not in (401, 403):
                raise
    return None


ViewerDep = Annotated[CurrentUser | None, Depends(get_viewer)]


def get_staff(viewer: ViewerDep) -> CurrentUser:
    """로그인한 교직원 누구나 (사용자 웹·관리자 웹 세션 모두)."""
    if viewer is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "로그인이 필요합니다")
    return viewer


StaffDep = Annotated[CurrentUser, Depends(get_staff)]


def limit_public(request: Request, viewer: ViewerDep) -> None:
    """누구나 볼 수 있는 변경·기본 시간표 목록. 비로그인만 요청 수를 제한한다."""
    if viewer is None:
        limit_anonymous(request, "changes")


PUBLIC_LIMIT = [Depends(limit_public)]

MAX_DAYS = 62
MAX_TERM_DAYS = 200  # 한 학기를 통째로 볼 수 있게


def date_range(max_days: int) -> Callable[..., tuple[dt.date, dt.date]]:
    def parse(
        date_from: Annotated[dt.date | None, Query(description="비면 오늘")] = None,
        date_to: Annotated[
            dt.date | None, Query(description=f"비면 date_from부터 7일. 최대 {max_days}일")
        ] = None,
    ) -> tuple[dt.date, dt.date]:
        start = date_from or dt.date.today()
        try:
            end = date_to or start + dt.timedelta(days=6)
        except OverflowError as e:
            raise InvalidError("조회할 수 있는 날짜 범위를 벗어났습니다") from e
        if end < start:
            raise InvalidError("date_to는 date_from 이후여야 합니다")
        if (end - start).days >= max_days:
            raise InvalidError(f"한 번에 {max_days}일까지 조회할 수 있습니다")
        return start, end

    return parse


DateRangeDep = Annotated[tuple[dt.date, dt.date], Depends(date_range(MAX_DAYS))]
TermRangeDep = Annotated[tuple[dt.date, dt.date], Depends(date_range(MAX_TERM_DAYS))]
