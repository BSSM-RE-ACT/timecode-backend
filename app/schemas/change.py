import datetime as dt
import uuid
from typing import Literal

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
    co_teacher_ids: list[int] = Field(
        default_factory=list,
        max_length=10,
        description="교체한 수업을 여럿이 가르치면 new_teacher_id 말고 나머지 교사",
    )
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
    co_teacher_ids: list[int] = Field(default_factory=list, max_length=10)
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


class CandidateQuery(CellRef):
    week: dt.date | None = Field(None, description="찾을 주의 아무 날짜. 비우면 고른 수업의 주")


class CheckedCellRef(CellRef):
    version: str | None = Field(
        None, max_length=500, description="보낸 값이 그 칸의 지금 version과 다르면 409"
    )


class CellSwap(BaseModel):
    source: CheckedCellRef = Field(description="끌어온 칸")
    target: CheckedCellRef = Field(description="놓은 칸. 비어 있으면 그 자리로 옮긴다")
    memo: str | None = None


class VersionedCellRef(CellRef):
    version: str = Field(
        max_length=500, description="저장하기 전 화면에 있던 version. 지금과 다르면 409"
    )


class SwapStep(BaseModel):
    source: VersionedCellRef
    target: VersionedCellRef


class SwapBatch(BaseModel):
    """차례로 적용하고 마지막 결과만 검사한다. 연쇄 교체는 중간에 잠깐 겹쳐도 된다."""

    swaps: list[SwapStep] = Field(min_length=1, max_length=20)
    memo: str | None = None


class SwapTarget(BaseModel):
    """고른 수업을 이 칸과 바꿀 수 있는지."""

    date: dt.date
    period_number: int
    group_id: int
    version: str
    kind: Literal["swap", "move"] = Field(description="move는 빈 칸으로 옮기는 것")
    ok: bool
    reason: str | None = Field(description="안 되는 이유")


class SwapChain(BaseModel):
    """2단계 연쇄 교체. steps를 그대로 POST /changes/swap-batch에 보내면 된다."""

    steps: list[SwapStep]


class SwapCandidates(BaseModel):
    source: VersionedCellRef
    targets: list[SwapTarget] = Field(description="같은 주 같은 학급의 모든 칸 (날짜·교시 순)")
    chains: list[SwapChain] = Field(
        description="바로 바꿀 수 없는 칸에 다른 칸을 거쳐 넣는 방법. 같은 날끼리 먼저"
    )


class ChangeBatchRead(BaseModel):
    changes: list[ChangeRead]
    warnings: list[IssueRead]


class ChangeValidation(BaseModel):
    ok: bool = Field(description="False면 이대로 등록할 때 409")
    conflicts: list[IssueRead]
    warnings: list[IssueRead]
