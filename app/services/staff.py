"""교직원 한 화면: 교사·로그인 명단·관리 권한을 한 사람 단위로 다룬다.

저장 규칙과 이력은 기준 데이터(services/master.py)와 같고, 한 트랜잭션으로 묶기만 한다.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import CurrentUser
from app.models.tables import ApiToken, Group, LoginLog, Roster, RosterKind, Teacher, User
from app.schemas import master as m
from app.schemas.staff import Level, StaffEdit, StaffRead, StaffVersions, StaffWrite
from app.services import master
from app.services.common import (
    ConflictError,
    InvalidError,
    NotFoundError,
    ServiceError,
    flush,
    rollback,
    write_log,
)

ADMIN_ROLES = {"admin", "super_admin"}
TEACHERS = master.RESOURCES["teachers"]
ROSTER = master.RESOURCES["roster"]


class ForbiddenError(ServiceError):
    status_code = 403


# ---------- 조회 ----------
def _is_root(email: str) -> bool:
    return email.lower() in get_settings().root_admins


def _level(user: User | None, email: str | None) -> Level:
    roles = set(user.roles) if user else set()
    if "super_admin" in roles or (email and _is_root(email)):
        return "super_admin"
    return "admin" if "admin" in roles else "none"


def list_staff(db: Session) -> list[StaffRead]:
    last_login = (
        select(LoginLog.user_id, func.max(LoginLog.created_at).label("at"))
        .where(LoginLog.success)
        .group_by(LoginLog.user_id)
        .subquery()
    )
    people = select(Teacher, Roster).join_from(
        Teacher, Roster, Teacher.roster_id == Roster.id, full=True
    )
    users = {
        user.email.lower(): (user, at)
        for user, at in db.execute(
            select(User, last_login.c.at).outerjoin(last_login, last_login.c.user_id == User.id)
        )
    }
    rows = []
    for teacher, roster in db.execute(people):
        user, at = users.pop(roster.email.lower(), (None, None)) if roster else (None, None)
        rows.append(_view(teacher, roster, user, at))
    # 명단에 없어도 로그인할 수 있는 사람은 루트 관리자뿐이다
    rows += [_view(None, None, user, at) for user, at in users.values() if _is_root(user.email)]
    return sorted(rows, key=lambda p: (p.name, p.key))


def _view(teacher: Teacher | None, roster: Roster | None, user: User | None, at: Any) -> StaffRead:
    email = roster.email if roster else user.email if user else None
    return StaffRead(
        key=f"t{teacher.id}" if teacher else f"r{roster.id}" if roster else f"u{user.id}",
        teacher_id=teacher.id if teacher else None,
        roster_id=roster.id if roster else None,
        teacher_version=teacher.version if teacher else None,
        roster_version=roster.version if roster else None,
        name=(teacher or roster or user).name,
        email=email,
        kind=RosterKind.teacher if teacher else roster.kind if roster else None,
        subjects=(teacher.subjects if teacher else None) or [],
        level=_level(user, email),
        root=bool(email and _is_root(email)),
        logged_in=bool(user and user.google_subject),
        last_login_at=at,
    )


def _one(db: Session, *, teacher_id: int | None = None, roster_id: int | None = None) -> StaffRead:
    for person in list_staff(db):
        if (teacher_id and person.teacher_id == teacher_id) or (
            roster_id and person.roster_id == roster_id
        ):
            return person
    raise NotFoundError("이미 지워졌거나 없는 항목입니다")


# ---------- 저장 ----------
@contextmanager
def _together(db: Session) -> Iterator[None]:
    """교사와 명단 중 하나라도 저장하지 못하면 모두 취소한다."""
    try:
        yield
    except ServiceError:
        rollback(db)
        raise


def _find(db: Session, key: str, versions: StaffVersions) -> tuple[Teacher | None, Roster | None]:
    kind, number = key[:1], key[1:]
    if kind not in ("t", "r") or not number.isascii() or not number.isdigit() or len(number) > 9:
        raise NotFoundError("이미 지워졌거나 없는 항목입니다")
    if kind == "t":
        teacher = db.get(Teacher, int(number), populate_existing=True)
        roster = db.get(Roster, teacher.roster_id) if teacher and teacher.roster_id else None
    else:
        roster = db.get(Roster, int(number), populate_existing=True)
        teacher = (
            db.scalar(select(Teacher).where(Teacher.roster_id == roster.id)) if roster else None
        )
    if teacher is None and roster is None:
        raise NotFoundError("이미 지워졌거나 없는 항목입니다")
    seen = (versions.teacher_version, versions.roster_version)
    if seen != (teacher and teacher.version, roster and roster.version):
        raise ConflictError(master.STALE)
    return teacher, roster


def _user_of(db: Session, roster: Roster) -> User | None:
    q = select(User).where(func.lower(User.email) == roster.email.lower())
    return db.scalar(q.with_for_update())


def _guard_login(db: Session, roster: Roster, actor: CurrentUser) -> User | None:
    """로그인 이메일을 바꾸거나 없애기 전에. 관리자의 로그인은 최고 관리자만 건드린다."""
    user = _user_of(db, roster)
    if roster.email.lower() == actor.email.lower():
        raise ConflictError("본인의 로그인 이메일은 바꾸거나 지울 수 없습니다")
    if _level(user, roster.email) != "none" and "super_admin" not in actor.roles:
        raise ForbiddenError("관리자의 로그인 이메일은 최고 관리자만 바꾸거나 지울 수 있습니다")
    return user


def _remove_roster(db: Session, roster: Roster, actor: CurrentUser) -> None:
    user = _guard_login(db, roster, actor)
    if user and not _is_root(user.email) and ADMIN_ROLES & set(user.roles):
        # 나중에 같은 이메일을 다시 넣어도 예전 권한이 살아나지 않게 한다
        change_roles(db, user, [], actor.id)
    master.remove(db, ROSTER, roster.id, roster.version, actor.id, commit=False)


def _save_roster(db: Session, roster: Roster | None, data: StaffWrite, actor: CurrentUser) -> int:
    body = {"name": data.name, "email": data.email, "kind": data.kind}
    if roster is None:
        # 명단에 먼저 올라와 있던 사람이면 새로 만들지 않고 잇는다
        q = select(Roster).where(func.lower(Roster.email) == data.email)
        roster = db.scalar(q.where(~select(Teacher).where(Teacher.roster_id == Roster.id).exists()))
        if roster is None or roster.kind != data.kind or data.kind != RosterKind.teacher:
            made = master.create(db, ROSTER, m.RosterWrite(**body), actor.id, commit=False)
            return made.id
    if roster.email.lower() == data.email:
        body["email"] = roster.email
    else:
        user = _guard_login(db, roster, actor)
        if user and user.google_subject is None:
            # 첫 로그인 전에 지정한 권한은 고친 이메일로 따라간다
            taken = select(User.id).where(func.lower(User.email) == data.email)
            if db.scalar(taken) is None:
                user.email = data.email
            elif ADMIN_ROLES & set(user.roles):
                change_roles(db, user, [], actor.id)
    if any(getattr(roster, name) != value for name, value in body.items()):
        patch = m.RosterPatch(version=roster.version, **body)
        master.edit(db, ROSTER, roster.id, patch, actor.id, commit=False)
    return roster.id


def _save_teacher(
    db: Session,
    teacher: Teacher | None,
    data: StaffWrite,
    roster_id: int | None,
    actor: CurrentUser,
) -> int:
    if teacher is None or teacher.name != data.name:
        same = select(Teacher.id).where(Teacher.name == data.name)
        if db.scalar(same.limit(1)) is not None:
            raise ConflictError(
                f"{data.name} 교사가 이미 있습니다. 같은 사람이면 그 줄을 고치고, "
                f"동명이인이면 '{data.name}A'처럼 구분해 주세요"
            )
    body: dict[str, Any] = {"name": data.name, "roster_id": roster_id, "subjects": data.subjects}
    if teacher is None:
        return master.create(db, TEACHERS, m.TeacherWrite(**body), actor.id, commit=False).id
    if any((getattr(teacher, name) or None) != (value or None) for name, value in body.items()):
        patch = m.TeacherPatch(version=teacher.version, **body)
        master.edit(db, TEACHERS, teacher.id, patch, actor.id, commit=False)
    return teacher.id


def save(db: Session, key: str | None, data: StaffWrite, actor: CurrentUser) -> StaffRead:
    """key가 없으면 추가."""
    if data.kind == RosterKind.staff and data.email is None:
        raise InvalidError("직원은 로그인할 학교 이메일이 필요합니다")
    with _together(db):
        teacher = roster = None
        if key is not None:
            assert isinstance(data, StaffEdit)
            teacher, roster = _find(db, key, data)

        if data.kind == RosterKind.staff and teacher is not None:
            _remove_teacher(db, teacher, actor, "수업이 있는 교사는 직원으로 바꿀 수 없습니다")
            teacher = None

        roster_id = teacher_id = None
        if data.email is not None:
            roster_id = _save_roster(db, roster, data, actor)
        if data.kind == RosterKind.teacher:
            teacher_id = _save_teacher(db, teacher, data, roster_id, actor)
        if data.email is None and roster is not None:
            _remove_roster(db, roster, actor)
        flush(db, commit=True)
    return _one(db, teacher_id=teacher_id, roster_id=roster_id)


def _remove_teacher(db: Session, teacher: Teacher, actor: CurrentUser, in_use: str) -> None:
    code = db.scalar(select(Group.code).where(Group.homeroom_teacher_id == teacher.id).limit(1))
    if code is not None:
        raise ConflictError(f"{code} 담임으로 등록되어 있습니다. 학급에서 담임을 먼저 바꾸세요")
    try:
        master.remove(db, TEACHERS, teacher.id, teacher.version, actor.id, commit=False)
    except ConflictError as e:
        raise ConflictError(in_use) from e


def delete(db: Session, key: str, versions: StaffVersions, actor: CurrentUser) -> None:
    with _together(db):
        teacher, roster = _find(db, key, versions)
        if teacher is not None:
            _remove_teacher(
                db,
                teacher,
                actor,
                "시간표에 수업이 있어 지울 수 없습니다. 로그인만 막으려면 이메일을 비우세요",
            )
        if roster is not None:
            _remove_roster(db, roster, actor)
        flush(db, commit=True)


# ---------- 권한 ----------
def change_roles(db: Session, user: User, roles: list[str], actor_id: int) -> None:
    """관리 권한만 교체한다. 모두 없어지면 업로드 토큰도 폐기한다. 커밋은 부른 쪽에서."""
    if _is_root(user.email) or actor_id == user.id:
        raise ConflictError("본인 및 환경변수 루트 권한은 변경할 수 없습니다.")
    previous = set(user.roles) & ADMIN_ROLES
    user.roles = sorted((set(user.roles) - ADMIN_ROLES) | set(roles))
    if previous and not roles:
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
                db, entity="api_tokens", entity_id=token_id, action="revoke", user_id=actor_id
            )
    write_log(
        db,
        entity="users",
        entity_id=user.id,
        action="roles",
        user_id=actor_id,
        before={"roles": sorted(previous)},
        after={"roles": sorted(roles)},
    )


def set_level(db: Session, roster_id: int, level: Level, actor: CurrentUser) -> StaffRead:
    """아직 로그인하지 않은 사람은 권한만 가진 사용자를 만들어 두고, 첫 로그인 때 잇는다."""
    with _together(db):
        roster = db.get(Roster, roster_id, with_for_update=True, populate_existing=True)
        if roster is None:
            raise NotFoundError("이미 지워졌거나 없는 항목입니다")
        user = _user_of(db, roster)
        if user is None:
            user = User(email=roster.email.lower(), name=roster.name, roles=[], roster_id=roster.id)
            db.add(user)
            flush(db)
        if _level(user, roster.email) != level:
            # super_admin은 admin 권한을 포함한다
            roles = {"none": [], "admin": ["admin"], "super_admin": ["admin", "super_admin"]}
            change_roles(db, user, roles[level], actor.id)
        flush(db, commit=True)
    return _one(db, roster_id=roster_id)
