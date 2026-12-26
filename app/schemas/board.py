import datetime as dt

from pydantic import BaseModel, Field

from app.models.tables import GroupType
from app.schemas.compare import LessonRead
from app.services.overlay import CellStatus


class BoardTeacher(BaseModel):
    id: int
    name: str


class BoardGroup(BaseModel):
    id: int
    code: str
    name: str
    type: GroupType
    grade: int | None = Field(description="방과후 강좌가 전 학년 대상이면 null")
    parent_ids: list[int] = Field(description="분반·이동수업이면 소속 반")


class BoardRoom(BaseModel):
    id: int
    name: str
    is_special: bool


class BoardSubject(BaseModel):
    id: int
    name: str


class BoardCell(LessonRead):
    """수업 한 칸. 휴강·행사여도 원래 수업 내용이 남아 있으니 status를 확인한다."""

    period_number: int
    group_id: int
    status: CellStatus
    base: LessonRead | None = Field(description="기본 시간표의 수업. 원래 없던 수업이면 null")
    locked: bool = Field(description="고정된 칸이라 바꿀 수 없음")
    change_ids: list[int]
    memo: str | None
    version: str = Field(
        description="교체를 저장할 때 그대로 보낸다. 그사이 칸이 바뀌었으면 409. "
        '목록에 없는 빈 칸은 "empty"'
    )


class BoardDay(BaseModel):
    date: dt.date
    day_off: bool = Field(description="공휴일·방학·학기 밖")
    cells: list[BoardCell]


class BoardRead(BaseModel):
    """칸에는 id만 있고 이름은 teachers·groups·rooms·subjects에서 찾는다."""

    teachers: list[BoardTeacher]
    groups: list[BoardGroup]
    rooms: list[BoardRoom]
    subjects: list[BoardSubject]
    days: list[BoardDay]
