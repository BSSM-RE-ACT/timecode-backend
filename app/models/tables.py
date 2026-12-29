"""타임코드 DB 모델 전체 (DBML 기준). Timezone: Asia/Seoul"""

# `date` 컬럼명이 타입 이름을 가리지 않도록 모듈째 import
import datetime as dt
import enum
import uuid
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


# ========== 공통 컬럼 헬퍼 ==========
def pk() -> Mapped[int]:
    return mapped_column(primary_key=True)


def fk(target: str, **kw: Any) -> Mapped[Any]:
    return mapped_column(ForeignKey(target, use_alter=kw.pop("use_alter", False)), **kw)


def small(**kw: Any) -> Mapped[Any]:
    return mapped_column(SmallInteger, **kw)


def tstz(**kw: Any) -> Mapped[Any]:
    return mapped_column(DateTime(timezone=True), **kw)


def now() -> Mapped[dt.datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


def pg_enum(e: type[enum.Enum], **kw: Any) -> Mapped[Any]:
    return mapped_column(Enum(e, values_callable=lambda x: [m.value for m in x]), **kw)


def version() -> Mapped[int]:
    """낙관적 잠금용. 고칠 때마다 1씩 올린다."""
    return mapped_column(server_default="1")


# ========== Enums ==========
class RosterKind(enum.StrEnum):
    teacher = "teacher"
    staff = "staff"


class GroupType(enum.StrEnum):
    class_ = "class"  # 반
    major = "major"  # 전공 분반
    elective = "elective"  # 선택 이동수업
    afterschool = "afterschool"  # 방과후 강좌


class ChangeScope(enum.StrEnum):
    all = "all"
    group = "group"
    teacher = "teacher"


class ChangeType(enum.StrEnum):
    swap = "swap"  # 교체
    substitute = "substitute"  # 보강
    cancel = "cancel"  # 휴강
    room = "room"  # 교실변경
    event = "event"  # 행사


class WriteSource(enum.StrEnum):
    web = "web"
    mcp = "mcp"


class SwapStatus(enum.StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class TokenAudience(enum.StrEnum):
    app = "app"
    admin = "admin"


class EventKind(enum.StrEnum):
    event = "event"  # 행사
    exam = "exam"  # 시험
    vacation = "vacation"  # 방학
    etc = "etc"  # 기타


class PushTarget(enum.StrEnum):
    device = "device"
    user = "user"


class BackupKind(enum.StrEnum):
    auto = "auto"
    manual = "manual"
    restore_test = "restore_test"


class FeedbackKind(enum.StrEnum):
    bug = "bug"  # 오류
    idea = "idea"  # 제안
    etc = "etc"  # 기타


# ========== 사람 (교직원만) ==========
class Roster(Base):
    """교직원 명단 (로그인 허용 목록)"""

    __tablename__ = "rosters"
    id: Mapped[int] = pk()
    email: Mapped[str] = mapped_column(String, unique=True)
    name: Mapped[str]
    kind: Mapped[RosterKind] = pg_enum(RosterKind)
    # users ↔ rosters 순환 참조라 FK는 테이블 생성 후 추가
    user_id: Mapped[int | None] = fk("users.id", use_alter=True)
    version: Mapped[int] = version()


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = pk()
    google_subject: Mapped[str | None] = mapped_column(String, unique=True)
    email: Mapped[str] = mapped_column(String, unique=True)
    name: Mapped[str]
    roles: Mapped[list[str]] = mapped_column(ARRAY(String))  # teacher/staff/admin/super_admin
    roster_id: Mapped[int | None] = fk("rosters.id")
    consented_at: Mapped[dt.datetime | None] = tstz()  # 개인정보 수집·이용 동의 시각


class Teacher(Base):
    __tablename__ = "teachers"
    id: Mapped[int] = pk()
    name: Mapped[str]
    roster_id: Mapped[int | None] = fk("rosters.id")
    subjects: Mapped[list[str] | None] = mapped_column(ARRAY(String))  # 담당 과목
    version: Mapped[int] = version()


# ========== 기간·교시 ==========
class Term(Base):
    __tablename__ = "terms"
    id: Mapped[int] = pk()
    code: Mapped[str] = mapped_column(String, unique=True)  # 예: 2027-1
    start_date: Mapped[dt.date]
    end_date: Mapped[dt.date]
    version: Mapped[int] = version()


class PeriodSet(Base):
    __tablename__ = "period_sets"
    id: Mapped[int] = pk()
    term_id: Mapped[int] = fk("terms.id")
    name: Mapped[str]  # 기본 / 단축 / 시험
    version: Mapped[int] = version()


class Period(Base):
    __tablename__ = "periods"
    __table_args__ = (UniqueConstraint("period_set_id", "number"),)
    id: Mapped[int] = pk()
    period_set_id: Mapped[int] = fk("period_sets.id")
    number: Mapped[int] = small()  # 정규 1~7 (MAX_PERIOD=7), 방과후 8~11
    start_time: Mapped[dt.time]
    end_time: Mapped[dt.time]


class DaySchedule(Base):
    """기본 교시표가 아닌 날만 등록"""

    __tablename__ = "day_schedules"
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    period_set_id: Mapped[int] = fk("period_sets.id")
    version: Mapped[int] = version()


class Holiday(Base):
    __tablename__ = "holidays"
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    name: Mapped[str]
    version: Mapped[int] = version()


class AcademicEvent(Base):
    __tablename__ = "academic_events"
    id: Mapped[int] = pk()
    start_date: Mapped[dt.date]
    end_date: Mapped[dt.date]
    title: Mapped[str]
    kind: Mapped[EventKind] = pg_enum(EventKind)


class SlotLock(Base):
    """칸 고정 (교체·변경 불가)"""

    __tablename__ = "slot_locks"
    id: Mapped[int] = pk()
    date: Mapped[dt.date | None]
    weekday: Mapped[int | None] = small()  # 1=월 ~ 5=금
    period_number: Mapped[int] = small()
    group_id: Mapped[int | None] = fk("groups.id")
    teacher_id: Mapped[int | None] = fk("teachers.id")
    room_id: Mapped[int | None] = fk("rooms.id")
    reason: Mapped[str | None]
    created_by: Mapped[int] = fk("users.id")


# ========== 수업 ==========
class Subject(Base):
    __tablename__ = "subjects"
    id: Mapped[int] = pk()
    name: Mapped[str] = mapped_column(String, unique=True)
    version: Mapped[int] = version()


class Room(Base):
    __tablename__ = "rooms"
    id: Mapped[int] = pk()
    name: Mapped[str] = mapped_column(String, unique=True)
    is_special: Mapped[bool] = mapped_column(Boolean, server_default="false")  # 특별실 여부
    version: Mapped[int] = version()


class Group(Base):
    __tablename__ = "groups"
    id: Mapped[int] = pk()
    code: Mapped[str] = mapped_column(String, unique=True)  # 예: 1-1, SW-A
    type: Mapped[GroupType] = pg_enum(GroupType)
    grade: Mapped[int | None] = small()  # 방과후 강좌가 전 학년 대상이면 비운다
    name: Mapped[str]
    home_room_id: Mapped[int | None] = fk("rooms.id")
    homeroom_teacher_id: Mapped[int | None] = fk("teachers.id")  # 담임
    version: Mapped[int] = version()


class GroupParent(Base):
    """group_id = 분반·이동수업, parent_group_id = 소속 반"""

    __tablename__ = "group_parents"
    group_id: Mapped[int] = fk("groups.id", primary_key=True)
    parent_group_id: Mapped[int] = fk("groups.id", primary_key=True)


class BaseSlot(Base):
    """기본 시간표"""

    __tablename__ = "base_slots"
    id: Mapped[int] = pk()
    term_id: Mapped[int] = fk("terms.id")
    weekday: Mapped[int] = small()  # 1=월 ~ 5=금
    period_number: Mapped[int] = small()
    subject_id: Mapped[int] = fk("subjects.id")
    room_id: Mapped[int | None] = fk("rooms.id")  # 비면 그룹 홈교실
    effective_from: Mapped[dt.date]
    effective_to: Mapped[dt.date | None]
    version: Mapped[int] = version()
    updated_at: Mapped[dt.datetime] = tstz(server_default=func.now(), onupdate=func.now())


class SlotGroup(Base):
    """합반 = N개 그룹"""

    __tablename__ = "slot_groups"
    slot_id: Mapped[int] = fk("base_slots.id", primary_key=True)
    group_id: Mapped[int] = fk("groups.id", primary_key=True)


class SlotTeacher(Base):
    """팀티칭 = N명"""

    __tablename__ = "slot_teachers"
    slot_id: Mapped[int] = fk("base_slots.id", primary_key=True)
    teacher_id: Mapped[int] = fk("teachers.id", primary_key=True)


# ========== 변경·이력 ==========
class Change(TimestampMixin, Base):
    __tablename__ = "changes"
    id: Mapped[int] = pk()
    date: Mapped[dt.date] = mapped_column(index=True)
    period_number: Mapped[int | None] = small()  # 비면 종일
    scope: Mapped[ChangeScope] = pg_enum(ChangeScope)
    group_id: Mapped[int | None] = fk("groups.id")
    teacher_id: Mapped[int | None] = fk("teachers.id")
    type: Mapped[ChangeType] = pg_enum(ChangeType)
    subject_id: Mapped[int | None] = fk("subjects.id")
    new_teacher_id: Mapped[int | None] = fk("teachers.id")
    # 교체한 수업을 여럿이 가르치면 new_teacher_id 말고 나머지 교사
    co_teacher_ids: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), default=list, server_default="{}"
    )
    room_id: Mapped[int | None] = fk("rooms.id")
    swap_pair_id: Mapped[uuid.UUID | None] = mapped_column(index=True)  # 교체·방과후 변경 2건 묶음
    memo: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = version()
    created_by: Mapped[int] = fk("users.id")
    source: Mapped[WriteSource] = pg_enum(WriteSource, server_default="web")


class SwapRequest(Base):
    __tablename__ = "swap_requests"
    id: Mapped[int] = pk()
    requester_id: Mapped[int] = fk("users.id")
    from_date: Mapped[dt.date]
    from_period: Mapped[int] = small()
    from_group_id: Mapped[int] = fk("groups.id")
    to_date: Mapped[dt.date]
    to_period: Mapped[int] = small()
    to_group_id: Mapped[int] = fk("groups.id")
    reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[SwapStatus] = pg_enum(SwapStatus, server_default="pending")
    reviewed_by: Mapped[int | None] = fk("users.id")
    change_ids: Mapped[list[int] | None] = mapped_column(ARRAY(Integer))  # 승인 시 생성된 Change


class ImportBatch(Base):
    __tablename__ = "import_batches"
    id: Mapped[int] = pk()
    user_id: Mapped[int] = fk("users.id")
    source: Mapped[WriteSource] = pg_enum(WriteSource)
    sheets: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    row_counts: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    dry_run_at: Mapped[dt.datetime | None] = tstz()
    committed_at: Mapped[dt.datetime | None] = tstz()
    reverted_at: Mapped[dt.datetime | None] = tstz()


class UndoStack(Base):
    """관리자가 한 번에 한 일. 딸린 이력은 ChangeLog.op_id"""

    __tablename__ = "undo_stacks"
    id: Mapped[int] = pk()
    user_id: Mapped[int] = fk("users.id")
    # 실행 취소 대상인지. 실행 취소 자체의 기록이거나 redo할 수 없게 된 작업이면 False
    stacked: Mapped[bool] = mapped_column(Boolean, server_default="true")
    undone_at: Mapped[dt.datetime | None] = tstz()
    created_at: Mapped[dt.datetime] = now()


class ChangeLog(Base):
    __tablename__ = "change_logs"
    __table_args__ = (Index("ix_change_logs_entity_entity_id", "entity", "entity_id"),)
    id: Mapped[int] = pk()
    batch_id: Mapped[int | None] = fk("import_batches.id")
    op_id: Mapped[int | None] = fk("undo_stacks.id", index=True)
    entity: Mapped[str]
    entity_id: Mapped[int]
    action: Mapped[str]
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    user_id: Mapped[int] = fk("users.id")
    source: Mapped[WriteSource] = pg_enum(WriteSource)
    created_at: Mapped[dt.datetime] = now()


# ========== 인증·알림 ==========
class DeviceSubscription(Base):
    """학생 기기 알림 (개인 식별 정보 없음)"""

    __tablename__ = "device_subscriptions"
    id: Mapped[int] = pk()
    push_token: Mapped[str] = mapped_column(String, unique=True)
    platform: Mapped[str]
    group_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    created_at: Mapped[dt.datetime] = now()


class PushToken(Base):
    __tablename__ = "push_tokens"
    token: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[int] = fk("users.id")
    platform: Mapped[str]


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    id: Mapped[int] = pk()
    user_id: Mapped[int] = fk("users.id")
    audience: Mapped[TokenAudience] = pg_enum(TokenAudience)
    expires_at: Mapped[dt.datetime] = tstz()
    revoked_at: Mapped[dt.datetime | None] = tstz()


class ApiToken(Base):
    __tablename__ = "api_tokens"
    id: Mapped[int] = pk()
    user_id: Mapped[int] = fk("users.id")
    scope: Mapped[str] = mapped_column(server_default="import")
    expires_at: Mapped[dt.datetime] = tstz()
    revoked_at: Mapped[dt.datetime | None] = tstz()
    last_used_at: Mapped[dt.datetime | None] = tstz()


# ========== 운영 ==========
class LoginLog(Base):
    """90일 보관"""

    __tablename__ = "login_logs"
    id: Mapped[int] = pk()
    user_id: Mapped[int | None] = fk("users.id")
    audience: Mapped[TokenAudience] = pg_enum(TokenAudience)
    ip: Mapped[str | None] = mapped_column(INET)
    user_agent: Mapped[str | None]
    success: Mapped[bool]
    created_at: Mapped[dt.datetime] = now()


class PushLog(Base):
    __tablename__ = "push_logs"
    id: Mapped[int] = pk()
    target: Mapped[PushTarget] = pg_enum(PushTarget)
    group_id: Mapped[int | None] = fk("groups.id")
    change_id: Mapped[int | None] = fk("changes.id")
    sent: Mapped[int] = mapped_column(server_default="0")
    failed: Mapped[int] = mapped_column(server_default="0")
    created_at: Mapped[dt.datetime] = now()


class BackupRun(Base):
    __tablename__ = "backup_runs"
    id: Mapped[int] = pk()
    kind: Mapped[BackupKind] = pg_enum(BackupKind)
    size: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str]
    location: Mapped[str | None]
    created_at: Mapped[dt.datetime] = now()


class SystemSetting(Base):
    """점검 모드 등"""

    __tablename__ = "system_settings"
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class Feedback(Base):
    """사용자 피드백. 누가 썼는지(이름·반·IP)는 저장하지 않는다."""

    __tablename__ = "feedbacks"
    id: Mapped[int] = pk()
    kind: Mapped[FeedbackKind] = pg_enum(FeedbackKind)
    page: Mapped[str]  # 어느 화면 (schemas/feedback.py Page)
    situation: Mapped[str | None] = mapped_column(Text)  # 무엇을 하던 중이었는지
    detail: Mapped[str] = mapped_column(Text)  # 생긴 일, 불편한 점
    expected: Mapped[str | None] = mapped_column(Text)  # 바라는 모습
    done: Mapped[bool] = mapped_column(Boolean, server_default="false")
    version: Mapped[int] = version()
    created_at: Mapped[dt.datetime] = now()
