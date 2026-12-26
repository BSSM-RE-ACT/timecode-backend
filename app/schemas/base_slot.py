import datetime as dt

from pydantic import BaseModel, Field

from app.schemas.common import AnyPeriodNumber, PeriodNumber, Version, Weekday


class BaseSlotCreate(BaseModel):
    term_id: int
    weekday: Weekday
    period_number: PeriodNumber
    subject_id: int
    room_id: int | None = Field(None, description="비면 그룹 홈교실")
    effective_from: dt.date
    effective_to: dt.date | None = None
    group_ids: list[int] = Field(min_length=1, description="합반이면 여러 개")
    teacher_ids: list[int] = Field(default_factory=list, description="팀티칭이면 여러 명")


class BaseSlotUpdate(BaseModel):
    """보낸 필드만 바뀐다. group_ids·teacher_ids를 보내면 통째로 교체."""

    version: Version
    term_id: int | None = None
    weekday: Weekday | None = None
    period_number: PeriodNumber | None = None
    subject_id: int | None = None
    room_id: int | None = None
    effective_from: dt.date | None = None
    effective_to: dt.date | None = None
    group_ids: list[int] | None = Field(None, min_length=1)
    teacher_ids: list[int] | None = None


class BaseSlotRead(BaseSlotCreate):
    id: int
    period_number: AnyPeriodNumber
    version: int
    updated_at: dt.datetime
