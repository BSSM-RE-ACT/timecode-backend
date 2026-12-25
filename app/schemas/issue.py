import datetime as dt
import enum

from pydantic import BaseModel, ConfigDict


class IssueCode(enum.StrEnum):
    teacher_double = "teacher_double"  # 교사가 같은 교시에 두 수업
    room_double = "room_double"  # 교실이 같은 교시에 두 수업
    group_double = "group_double"  # 반 수업과 그 반의 분반 수업이 겹침
    slot_locked = "slot_locked"  # 고정된 칸을 바꿈
    no_effect = "no_effect"  # 변경이 걸리는 수업이 없음
    swap_unpaired = "swap_unpaired"  # 교체가 2건으로 묶이지 않음


class Severity(enum.StrEnum):
    error = "error"  # 등록을 막는다
    warning = "warning"  # 알려주기만 한다


class IssueRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: IssueCode
    severity: Severity
    date: dt.date
    period_number: int | None
    message: str
    group_ids: list[int]
    teacher_id: int | None
    room_id: int | None
    change_ids: list[int]


class ConflictResponse(BaseModel):
    """409 응답. 동시 수정 등 다른 409에는 conflicts가 없다."""

    detail: str
    conflicts: list[IssueRead] | None = None
