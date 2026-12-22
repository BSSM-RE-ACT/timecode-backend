import datetime as dt

from pydantic import BaseModel, Field

from app.services.overlay import CellStatus


class LessonRead(BaseModel):
    subject_id: int | None
    teacher_ids: list[int]
    room_id: int | None


class CellDiff(BaseModel):
    """기본 시간표와 달라진 칸 하나."""

    date: dt.date
    period_number: int
    group_id: int
    status: CellStatus
    before: LessonRead | None  # 기본 시간표에 없던 수업이면 null
    after: LessonRead | None  # 휴강·행사로 수업이 없으면 null
    change_ids: list[int]
    memo: str | None = Field(description="비로그인 조회에서는 항상 null")
