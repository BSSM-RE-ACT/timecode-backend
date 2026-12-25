import datetime as dt
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.change import CellSwap, ChangeCreate
from app.schemas.free import FreeTeacher

Intent = Literal["substitute", "cancel", "room", "swap", "event", "other"]


class AssistantAsk(BaseModel):
    text: str = Field(
        min_length=1, max_length=3000, description="한 문장이나, 여러 줄을 붙여넣은 글"
    )


class Understood(BaseModel):
    """문장에서 찾아낸 말과 실제로 읽은 값. 사람이 맞는지 확인하는 용도."""

    label: str = Field(description="날짜·교시·학급 등")
    text: str = Field(description="문장에 쓰인 말")
    value: str | None = Field(description="읽은 값. 못 읽었으면 null")


class DraftChange(BaseModel):
    label: str = Field(description="예: 12/28(월) 3교시 1학년 2반 수학 · 김민준")
    change: ChangeCreate = Field(description="보강이면 new_teacher_id를 골라 채운 뒤 등록한다")
    candidates: list[FreeTeacher] = Field(
        default_factory=list, description="보강 후보. 추천 순 (app/services/recommend.py)"
    )


class DraftSwap(BaseModel):
    source_label: str
    target_label: str
    swap: CellSwap


class AssistantDraft(BaseModel):
    """저장하지 않은 초안. /changes/batch 또는 /changes/swap으로 사람이 확인하고 저장한다."""

    intent: Intent
    confidence: float
    understood: list[Understood]
    questions: list[str] = Field(description="더 알려 줘야 하는 것. 비어 있으면 바로 확인 가능")
    notes: list[str] = Field(description="알려 줄 것 (그날 수업 없음 등)")
    changes: list[DraftChange]
    swap: DraftSwap | None = None


class DraftItem(BaseModel):
    text: str = Field(description="이 초안을 만든 줄")
    draft: AssistantDraft


class AssistantDrafts(BaseModel):
    items: list[DraftItem]
    skipped: list[str] = Field(description="변경이 아니라고 보고 넘긴 줄. 사람이 확인한다")


class NoticeRead(BaseModel):
    date: dt.date
    count: int = Field(description="바뀐 칸 수")
    text: str = Field(description="복사해서 쓰는 안내문. 교사 이름은 가린다")


class SheetRow(BaseModel):
    """기본시간표 양식의 한 줄"""

    source: str = Field("", max_length=200, description="원본 위치. 예: 1학년!C4")
    day: str = Field(max_length=10)
    period: int = Field(ge=1, le=7)
    group: str = Field(max_length=100)
    subject: str = Field(max_length=100)
    teacher: str = Field("", max_length=200, description="여러 명이면 쉼표로 나눔")
    room: str = Field("", max_length=100, description="비면 홈교실")


class UnknownValue(BaseModel):
    """기준 데이터에 없는 이름. 사람이 고를 때까지 원본 글자를 그대로 둔다."""

    field: Literal["group", "subject", "teacher", "room"]
    text: str
    count: int
    suggestions: list[str]


class SheetFit(BaseModel):
    rows: list[SheetRow]
    unknown: list[UnknownValue]
    notes: list[str] = Field(description="읽지 못한 칸 등")


class SheetExport(BaseModel):
    term_code: str = Field(max_length=50)
    effective_from: dt.date
    rows: list[SheetRow] = Field(min_length=1, max_length=5000)
