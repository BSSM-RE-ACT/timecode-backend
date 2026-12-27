import datetime as dt

from pydantic import BaseModel, Field

from app.schemas.timetable import TimetableRead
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


class SlotPosition(BaseModel):
    weekday: int = Field(description="1=월 ~ 7=일")
    period_number: int


class TimetableCompare(BaseModel):
    """두 시간표를 나란히. 주가 달라도 요일·교시가 같은 칸끼리 견준다."""

    left: TimetableRead
    right: TimetableRead
    different: list[SlotPosition] = Field(
        description="내용이 다른 칸. 대상이 서로 다르면 교실과 대상 자신은 빼고 견준다"
    )
