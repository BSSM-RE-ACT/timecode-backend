from datetime import date, datetime, time, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import aliased

from app.api.deps import DbDep
from app.api.routes.health import health_deep
from app.core.config import get_settings
from app.core.security import CurrentUser, require_role
from app.models.tables import (
    ApiToken,
    BackupKind,
    BackupRun,
    ChangeLog,
    DeviceSubscription,
    Group,
    LoginLog,
    PushLog,
    PushTarget,
    Roster,
    RosterKind,
    SystemSetting,
    TokenAudience,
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
From = Annotated[date | None, Query(alias="from", description="한국 날짜. 이날부터")]
To = Annotated[date | None, Query(alias="to", description="한국 날짜. 이날까지")]
Role = Literal["admin", "super_admin"]


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(), ZoneInfo("Asia/Seoul"))


def private(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/admin/ops", tags=["operations"], dependencies=[Depends(super_admin), Depends(private)]
)
public = APIRouter(tags=["operations"])


class Roles(BaseModel):
    roles: list[Role] = Field(max_length=2)


class UserView(BaseModel):
    email: str
    name: str
    kind: RosterKind | None = Field(description="명단 구분. 명단에 없으면 null")
    user_id: int | None = Field(description="한 번도 로그인하지 않았으면 null")
    roles: list[str]
    root: bool = Field(description="환경변수 루트 관리자. 권한을 바꿀 수 없다")
    consented_at: datetime | None
    last_login_at: datetime | None


def view(roster: Roster | None, user: User | None, last_login_at: datetime | None) -> UserView:
    email = user.email if user else roster.email
    root = email.lower() in get_settings().root_admins
    roles = set(user.roles if user else ()) & {"admin", "super_admin"}
    if roster:
        roles.add(str(roster.kind))
    if root:
        roles.add("super_admin")
    return UserView(
        email=email,
        name=roster.name if roster else user.name,
        kind=roster.kind if roster else None,
        user_id=user.id if user else None,
        roles=sorted(roles),
        root=root,
        consented_at=user.consented_at if user else None,
        last_login_at=last_login_at,
    )


def user_rows():
    """교직원 명단 기준. 명단에 없는 사용자(루트 관리자 등)도 넣는다."""
    last_login = (
        select(LoginLog.user_id, func.max(LoginLog.created_at).label("at"))
        .where(LoginLog.success)
        .group_by(LoginLog.user_id)
        .subquery()
    )
    return (
        select(Roster, User, last_login.c.at)
        .join_from(Roster, User, func.lower(Roster.email) == func.lower(User.email), full=True)
        .outerjoin(last_login, last_login.c.user_id == User.id)
    )


@router.get("/users")
def users(db: DbDep, q: str = "") -> list[UserView]:
    name = func.coalesce(Roster.name, User.name)
    email = func.coalesce(Roster.email, User.email)
    stmt = user_rows().order_by(name, email)
    if q:
        stmt = stmt.where(name.icontains(q, autoescape=True) | email.icontains(q, autoescape=True))
    return [view(*row) for row in db.execute(stmt)]


class LoginLogView(BaseModel):
    id: int
    user_name: str | None
    audience: TokenAudience
    ip: str | None
    user_agent: str | None
    success: bool
    created_at: datetime


@router.get("/login-logs")
def login_logs(
    db: DbDep,
    user_id: int | None = None,
    start: From = None,
    limit: Limit = 100,
    offset: Offset = 0,
) -> list[LoginLogView]:
    stmt = select(LoginLog, User.name).outerjoin(User, User.id == LoginLog.user_id)
    if user_id is not None:
        stmt = stmt.where(LoginLog.user_id == user_id)
    if start:
        stmt = stmt.where(LoginLog.created_at >= midnight(start))
    rows = db.execute(stmt.order_by(LoginLog.id.desc()).limit(limit).offset(offset))
    return [
        LoginLogView(
            id=log.id,
            user_name=name,
            audience=log.audience,
            ip=str(log.ip) if log.ip else None,
            user_agent=log.user_agent,
            success=log.success,
            created_at=log.created_at,
        )
        for log, name in rows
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
    db.flush()
    after = view(*db.execute(user_rows().where(User.id == user.id)).one())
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
    user_name: str
    scope: str
    expires_at: datetime
    revoked_at: datetime | None
    last_used_at: datetime | None


class Issued(TokenView):
    token: str


def token_view(token: ApiToken, user_name: str) -> dict[str, Any]:
    return {
        "id": token.id,
        "user_id": token.user_id,
        "user_name": user_name,
        "scope": token.scope,
        "expires_at": token.expires_at,
        "revoked_at": token.revoked_at,
        "last_used_at": token.last_used_at,
    }


@router.get("/tokens")
def tokens(db: DbDep, limit: Limit = 50, offset: Offset = 0) -> list[TokenView]:
    rows = db.execute(
        select(ApiToken, User.name)
        .join(User, User.id == ApiToken.user_id)
        .where(ApiToken.scope == "import")
        .order_by(ApiToken.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return [TokenView(**token_view(token, name)) for token, name in rows]


@router.post("/tokens", status_code=201)
def create_token(body: TokenRequest, db: DbDep, actor: Actor) -> Issued:
    require_writable(db)
    user = db.get(User, body.user_id, with_for_update=True)
    if not user:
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
    result = Issued(**token_view(record, user.name), token=secret)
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


class RestoreTest(BaseModel):
    status: str
    created_at: datetime


class Backup(BaseModel):
    id: int
    kind: BackupKind
    status: str
    size: int | None
    location: str | None
    created_at: datetime
    restore_test: RestoreTest | None = Field(description="이 백업으로 한 마지막 복구 테스트")


@router.get("/backups")
def backups(db: DbDep, limit: Limit = 50, offset: Offset = 0) -> list[Backup]:
    # 복구 테스트는 별도 행으로 쌓이고, 어느 백업인지는 파일 이름(location)으로 안다 (backup.sh)
    test, tested = aliased(BackupRun), aliased(BackupRun)
    latest = (
        select(func.max(test.id))
        .where(test.kind == BackupKind.restore_test, test.location == BackupRun.location)
        .correlate(BackupRun)
        .scalar_subquery()
    )
    rows = db.execute(
        select(BackupRun, tested)
        .outerjoin(tested, tested.id == latest)
        .where(BackupRun.kind != BackupKind.restore_test)
        .order_by(BackupRun.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return [
        Backup(
            id=run.id,
            kind=run.kind,
            status=run.status,
            size=run.size,
            location=run.location,
            created_at=run.created_at,
            restore_test=result and RestoreTest(status=result.status, created_at=result.created_at),
        )
        for run, result in rows
    ]


class PushLogView(BaseModel):
    id: int
    target: PushTarget
    group_name: str | None
    change_id: int | None
    sent: int
    failed: int
    created_at: datetime


@router.get("/push-logs")
def push_logs(
    db: DbDep, start: From = None, limit: Limit = 100, offset: Offset = 0
) -> list[PushLogView]:
    stmt = select(PushLog, Group.name).outerjoin(Group, Group.id == PushLog.group_id)
    if start:
        stmt = stmt.where(PushLog.created_at >= midnight(start))
    rows = db.execute(stmt.order_by(PushLog.id.desc()).limit(limit).offset(offset))
    return [
        PushLogView(
            id=log.id,
            target=log.target,
            group_name=name,
            change_id=log.change_id,
            sent=log.sent,
            failed=log.failed,
            created_at=log.created_at,
        )
        for log, name in rows
    ]


class GroupDevices(BaseModel):
    group_id: int
    group_name: str
    devices: int


class SubscriptionSummary(BaseModel):
    total: int = Field(description="기기 수. 한 기기가 여러 반을 구독할 수 있어 반별 합과 다르다")
    groups: list[GroupDevices]


@router.get("/subscriptions/summary")
def subscription_summary(db: DbDep) -> SubscriptionSummary:
    rows = db.execute(
        select(Group.id, Group.name, func.count())
        .join(DeviceSubscription, Group.id == DeviceSubscription.group_ids.any_())
        .group_by(Group.id)
        .order_by(Group.grade, Group.code)
    )
    return SubscriptionSummary(
        total=db.scalar(select(func.count()).select_from(DeviceSubscription)),
        groups=[GroupDevices(group_id=i, group_name=name, devices=n) for i, name, n in rows],
    )


class Audit(BaseModel):
    id: int
    entity: str
    entity_id: int
    action: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    user_id: int
    user_name: str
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
    start: From = None,
    end: To = None,
    before_id: Annotated[int | None, Query(description="더 보기: 앞서 받은 마지막 id")] = None,
    limit: Limit = 50,
) -> list[Audit]:
    """최신순."""
    stmt = select(ChangeLog, User.name).join(User, User.id == ChangeLog.user_id)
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
        stmt = stmt.where(ChangeLog.created_at >= midnight(start))
    if end:
        stmt = stmt.where(ChangeLog.created_at < midnight(end) + timedelta(days=1))
    if before_id is not None:
        stmt = stmt.where(ChangeLog.id < before_id)
    return [
        Audit(
            id=log.id,
            entity=log.entity,
            entity_id=log.entity_id,
            action=log.action,
            before=log.before,
            after=log.after,
            user_id=log.user_id,
            user_name=name,
            batch_id=log.batch_id,
            source=log.source,
            created_at=log.created_at,
        )
        for log, name in db.execute(stmt.order_by(ChangeLog.id.desc()).limit(limit))
    ]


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
