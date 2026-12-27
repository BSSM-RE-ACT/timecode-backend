import datetime as dt
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.models.tables import WriteSource
from app.schemas.common import AnyPeriodNumber, Weekday


class LogRead(BaseModel):
    id: int
    entity: str = Field(description="change, base_slot, slot_lock, holiday, day_schedule")
    entity_id: int
    action: str
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    user_id: int
    user_name: str
    source: WriteSource
    created_at: dt.datetime
    can_revert: bool = Field(description="이미 되돌렸거나 그 뒤에 다시 수정됐으면 false")


class ImportBatchRead(BaseModel):
    """커밋된 엑셀 업로드 1건."""

    id: int
    user_name: str
    source: WriteSource
    row_counts: dict[str, int]
    committed_at: dt.datetime
    reverted_at: dt.datetime | None


Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class LockCreate(BaseModel):
    """비운 조건은 따지지 않는다. 날짜도 요일도 비우면 매일."""

    date: dt.date | None = None
    weekday: Weekday | None = None
    period_number: AnyPeriodNumber
    group_id: int | None = None
    teacher_id: int | None = None
    room_id: int | None = None
    reason: Reason | None = None

    @model_validator(mode="after")
    def _date_or_weekday(self) -> Self:
        if self.date is not None and self.weekday is not None:
            raise ValueError("날짜와 요일은 하나만 고를 수 있습니다")
        return self


class LockRead(LockCreate):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_by: int
