"""교직원 세션과 권한 확인."""

from collections.abc import Callable
from typing import Literal

from fastapi import Depends, HTTPException, Request, status

from app.api.routes.auth import (
    ACCESS_COOKIE,
    REFRESH_COOKIE,
    authenticated_account,
    request_cookie,
    verify_admin_host,
    verify_origin,
)

Role = Literal["teacher", "staff", "admin", "super_admin"]


class CurrentUser:
    def __init__(self, id: int, email: str, name: str, roles: list[str]):
        self.id = id
        self.email = email
        self.name = name
        self.roles = roles


def get_current_user(request: Request) -> CurrentUser:
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        verify_origin(request)
    account = authenticated_account(
        request.cookies.get(ACCESS_COOKIE), request.cookies.get(REFRESH_COOKIE)
    )
    return CurrentUser(account["id"], account["email"], account["name"], account["roles"])


def get_admin_user(request: Request) -> CurrentUser:
    verify_admin_host(request)
    verify_origin(request, "admin")
    account = authenticated_account(
        request_cookie(request, ACCESS_COOKIE, "admin"),
        request_cookie(request, REFRESH_COOKIE, "admin"),
        "admin",
    )
    return CurrentUser(account["id"], account["email"], account["name"], account["roles"])


def require_role(*roles: Role, admin_session: bool = False) -> Callable[..., CurrentUser]:
    """사용 예: `user = Depends(require_role("admin"))`"""

    authenticate = get_admin_user if admin_session else get_current_user

    def checker(user: CurrentUser = Depends(authenticate)) -> CurrentUser:
        if not set(roles) & set(user.roles):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "권한이 없습니다")
        return user

    return checker
