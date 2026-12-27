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


class PlanLesson(BaseModel):
    """새로 짠 시간표의 한 칸. 이어지는 수업도 교시마다 하나씩 보낸다."""

    weekday: Weekday
    period_number: PeriodNumber
    subject_id: int
    room_id: int | None = Field(None, description="비면 그룹 홈교실")
    group_ids: list[int] = Field(min_length=1)
    teacher_ids: list[int] = Field(default_factory=list)


class SlotVersion(BaseModel):
    id: int
    version: Version


class PlanWrite(BaseModel):
    """group_ids 학급의 정규 수업을 effective_from부터 lessons로 통째로 바꾼다."""

    term_id: int
    effective_from: dt.date
    group_ids: list[int] = Field(min_length=1, description="시간표를 바꿀 학급")
    lessons: list[PlanLesson] = Field(min_length=1, max_length=2000)
    replaces: list[SlotVersion] = Field(
        description="화면에서 확인한, 이번에 없어지거나 끝나는 칸. 지금과 다르면 409"
    )


class PlanSaved(BaseModel):
    batch_id: int = Field(description="업로드처럼 이력에서 한 번에 되돌릴 수 있다")
    created: int
    replaced: int
