import datetime as dt

from pydantic import BaseModel, Field


class FreeTeacher(BaseModel):
    id: int
    name: str
    subjects: list[str] = Field(description="담당 과목")
    day_hours: int = Field(description="그날 전체 수업 시수. 적은 순으로 정렬")


class FreeRoom(BaseModel):
    id: int
    name: str


class FreeTeacherPeriod(BaseModel):
    period_number: int
    teachers: list[FreeTeacher]


class FreeRoomPeriod(BaseModel):
    period_number: int
    rooms: list[FreeRoom]


class FreeTeachersRead(BaseModel):
    date: dt.date
    day_off: bool = Field(description="공휴일·방학·학기 밖이면 true이고 periods는 비어 있다")
    periods: list[FreeTeacherPeriod]


class FreeRoomsRead(BaseModel):
    date: dt.date
    day_off: bool = Field(description="공휴일·방학·학기 밖이면 true이고 periods는 비어 있다")
    periods: list[FreeRoomPeriod]
