from datetime import datetime
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update

from app.api.deps import DbDep
from app.api.routes.health import health_deep
from app.core.config import get_settings
from app.core.security import CurrentUser, require_role
from app.models.tables import (
    ApiToken,
    BackupRun,
    ChangeLog,
    Roster,
    SystemSetting,
    User,
    WriteSource,
)
from app.services.common import write_log
from app.services.maintenance import KEY, Maintenance, current, lock, require_writable
from mcp_server.tokens import issue_record

super_admin = require_role("super_admin", admin_session=True)
Actor = Annotated[CurrentUser, Depends(super_admin)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
Role = Literal["admin", "super_admin"]


def private(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/admin/ops", tags=["operations"], dependencies=[Depends(super_admin), Depends(private)]
)
public = APIRouter(tags=["operations"])


class Roles(BaseModel):
    roles: list[Role] = Field(max_length=2)


class UserView(BaseModel):
    id: int
    name: str
    email: str
    roles: list[str]
    root: bool


def view(user, kind):
    root = user.email.lower() in get_settings().root_admins
    roles = set(user.roles) & {"admin", "super_admin"}
    if kind:
        roles.add(kind.value)
    if root:
        roles.add("super_admin")
    return UserView(id=user.id, name=user.name, email=user.email, roles=sorted(roles), root=root)


@router.get("/users")
def users(db: DbDep, q: str = "", limit: Limit = 50, offset: Offset = 0) -> list[UserView]:
    stmt = select(User, Roster.kind).outerjoin(
        Roster, func.lower(Roster.email) == func.lower(User.email)
    )
    if q:
        stmt = stmt.where(
            User.name.icontains(q, autoescape=True) | User.email.icontains(q, autoescape=True)
        )
    return [
        view(u, kind) for u, kind in db.execute(stmt.order_by(User.id).limit(limit).offset(offset))
    ]


@router.put("/users/{user_id}/roles")
def set_roles(user_id: int, body: Roles, db: DbDep, actor: Actor) -> UserView:
    """관리 권한만 교체한다. 교직원 구분은 유지한다."""
    require_writable(db)
    user = db.get(User, user_id, with_for_update=True)
    if not user:
        raise HTTPException(404, "사용자가 없습니다.")
    if user.email.lower() in get_settings().root_admins or actor.id == user.id:
        raise HTTPException(409, "본인 및 환경변수 루트 권한은 변경할 수 없습니다.")
    previous = set(user.roles) & {"admin", "super_admin"}
    user.roles = sorted((set(user.roles) - previous) | set(body.roles))
    if previous and not body.roles:
        revoked = db.scalars(
            update(ApiToken)
            .where(
                ApiToken.user_id == user.id,
                ApiToken.scope == "import",
                ApiToken.revoked_at.is_(None),
            )
            .values(revoked_at=func.now())
            .returning(ApiToken.id)
        )
        for token_id in revoked:
            write_log(
                db, entity="api_tokens", entity_id=token_id, action="revoke", user_id=actor.id
            )
    kind = db.scalar(select(Roster.kind).where(func.lower(Roster.email) == user.email.lower()))
    after = view(user, kind)
    write_log(
        db,
        entity="users",
        entity_id=user.id,
        action="roles",
        user_id=actor.id,
        before=Roles(roles=sorted(previous)),
        after=body,
    )
    db.commit()
    return after


class TokenRequest(BaseModel):
    user_id: int = Field(gt=0)


class TokenView(TokenRequest):
    id: int
    scope: str
    expires_at: datetime
    revoked_at: datetime | None
    last_used_at: datetime | None


class Issued(TokenView):
    token: str


@router.get("/tokens")
def tokens(db: DbDep, limit: Limit = 50, offset: Offset = 0) -> list[TokenView]:
    return list(
        db.scalars(
            select(ApiToken)
            .where(ApiToken.scope == "import")
            .order_by(ApiToken.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )


@router.post("/tokens", status_code=201)
def create_token(body: TokenRequest, db: DbDep, actor: Actor) -> Issued:
    require_writable(db)
    if not db.get(User, body.user_id, with_for_update=True):
        raise HTTPException(404, "사용자가 없습니다.")
    try:
        record, secret = issue_record(db, body.user_id)
    except PermissionError as exc:
        raise HTTPException(403, "토큰 발급 대상이 아닙니다.") from exc
    except RuntimeError as exc:
        raise HTTPException(503, "토큰 서명 키를 확인하세요.") from exc
    write_log(
        db, entity="api_tokens", entity_id=record.id, action="issue", user_id=actor.id, after=body
    )
    result = Issued(
        **TokenView.model_validate(record, from_attributes=True).model_dump(), token=secret
    )
    db.commit()
    return result


@router.delete("/tokens/{token_id}", status_code=204)
def revoke(token_id: int, db: DbDep, actor: Actor):
    require_writable(db)
    record = db.get(ApiToken, token_id, with_for_update=True)
    if not record or record.scope != "import":
        raise HTTPException(404, "토큰이 없습니다.")
    if not record.revoked_at:
        record.revoked_at = func.now()
        write_log(db, entity="api_tokens", entity_id=token_id, action="revoke", user_id=actor.id)
        db.commit()


@router.get("/health")
def health() -> dict[str, str]:
    status = health_deep()
    origin = get_settings().web_origin.rstrip("/")
    status["tunnel"] = "unconfigured"
    if origin.startswith("https://"):
        status["tunnel"] = "error"
        try:
            response = httpx.get(origin + "/api/health", timeout=2, follow_redirects=False)
            if response.status_code == 200 and response.json() == {"status": "ok"}:
                status["tunnel"] = "ok"
        except (httpx.HTTPError, ValueError):
            pass
    return status


class Backup(BaseModel):
    id: int
    kind: str
    status: str
    size: int | None
    location: str | None
    created_at: datetime


@router.get("/backups")
def backups(db: DbDep, limit: Limit = 50, offset: Offset = 0) -> list[Backup]:
    return list(
        db.scalars(select(BackupRun).order_by(BackupRun.id.desc()).limit(limit).offset(offset))
    )


class Audit(BaseModel):
    id: int
    entity: str
    entity_id: int
    action: str
    user_id: int
    batch_id: int | None
    source: WriteSource
    created_at: datetime


@router.get("/audit")
def audit(
    db: DbDep,
    entity: str | None = None,
    entity_id: int | None = None,
    action: str | None = None,
    user_id: int | None = None,
    source: WriteSource | None = None,
    batch_id: int | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[Audit]:
    stmt = select(ChangeLog)
    for field, value in (
        (ChangeLog.entity, entity),
        (ChangeLog.entity_id, entity_id),
        (ChangeLog.user_id, user_id),
        (ChangeLog.source, source),
        (ChangeLog.action, action),
        (ChangeLog.batch_id, batch_id),
    ):
        if value is not None:
            stmt = stmt.where(field == value)
    if start:
        stmt = stmt.where(ChangeLog.created_at >= start)
    if end:
        stmt = stmt.where(ChangeLog.created_at < end)
    return list(db.scalars(stmt.order_by(ChangeLog.id.desc()).limit(limit).offset(offset)))


@public.get("/maintenance", dependencies=[Depends(private)])
def maintenance(db: DbDep) -> Maintenance:
    return current(db)


@router.put("/maintenance")
def toggle(body: Maintenance, db: DbDep, actor: Actor) -> Maintenance:
    lock(db, exclusive=True)
    before = current(db)
    db.merge(SystemSetting(key=KEY, value=body.model_dump()))
    write_log(
        db,
        entity="system_settings",
        entity_id=0,
        action=KEY,
        user_id=actor.id,
        before=before,
        after=body,
    )
    db.commit()
    return body
