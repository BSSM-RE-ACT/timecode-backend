import datetime as dt
import uuid

from pydantic import BaseModel, ConfigDict, Field

from app.models.tables import ChangeScope, ChangeType, WriteSource
from app.schemas.common import AnyPeriodNumber, PeriodNumber, Version
from app.schemas.issue import IssueRead


class ChangeCreate(BaseModel):
    date: dt.date
    period_number: PeriodNumber | None = Field(None, description="비면 종일")
    scope: ChangeScope
    group_id: int | None = Field(None, description="scope=group이면 필수")
    teacher_id: int | None = Field(None, description="scope=teacher이면 필수")
    type: ChangeType
    subject_id: int | None = None
    new_teacher_id: int | None = Field(None, description="type=substitute(보강)이면 필수")
    room_id: int | None = Field(None, description="type=room(교실변경)이면 필수")
    swap_pair_id: uuid.UUID | None = Field(
        None, description="교체·방과후 변경 2건 묶음. 하나를 지우면 같이 지워진다"
    )
    memo: str | None = None


class ChangeUpdate(BaseModel):
    """보낸 필드만 바뀐다."""

    version: Version
    date: dt.date | None = None
    period_number: PeriodNumber | None = None
    scope: ChangeScope | None = None
    group_id: int | None = None
    teacher_id: int | None = None
    type: ChangeType | None = None
    subject_id: int | None = None
    new_teacher_id: int | None = None
    room_id: int | None = None
    swap_pair_id: uuid.UUID | None = None
    memo: str | None = None


class ChangeRead(ChangeCreate):
    model_config = ConfigDict(from_attributes=True)

    id: int
    period_number: AnyPeriodNumber | None = Field(None, description="비면 종일")
    memo: str | None = Field(None, description="비로그인 조회에서는 항상 null")
    version: int
    created_by: int
    source: WriteSource
    created_at: dt.datetime
    updated_at: dt.datetime


class ChangeDeleted(BaseModel):
    id: int
    deleted_at: dt.datetime


class ChangeBatch(BaseModel):
    changes: list[ChangeCreate] = Field(min_length=1, max_length=50)


class CellRef(BaseModel):
    """그날 시간표의 한 칸."""

    date: dt.date
    period_number: PeriodNumber
    group_id: int


class CellSwap(BaseModel):
    source: CellRef = Field(description="끌어온 칸")
    target: CellRef = Field(description="놓은 칸. 비어 있으면 그 자리로 옮긴다")
    memo: str | None = None


class ChangeBatchRead(BaseModel):
    changes: list[ChangeRead]
    warnings: list[IssueRead]


class ChangeValidation(BaseModel):
    ok: bool = Field(description="False면 이대로 등록할 때 409")
    conflicts: list[IssueRead]
    warnings: list[IssueRead]
