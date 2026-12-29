import datetime as dt

from pydantic import BaseModel, Field

from app.services.overlay import CellStatus


class NamedItem(BaseModel):
    id: int
    name: str


class Lesson(BaseModel):
    subject: NamedItem | None
    teachers: list[NamedItem]
    room: NamedItem | None


class TimetableCell(Lesson):
    period_number: int
    group: NamedItem
    status: CellStatus
    changed: bool
    original: Lesson | None = None


class TimetableDay(BaseModel):
    date: dt.date
    holiday: str | None = Field(None, description="공휴일·방학이면 그 이름. 이때 cells는 비어 있다")
    cells: list[TimetableCell]


class TimetableRead(BaseModel):
    start_date: dt.date
    end_date: dt.date
    days: list[TimetableDay]


class MyTimetableRead(TimetableRead):
    homeroom: NamedItem | None = Field(None, description="담임을 맡은 학급. 없으면 null")
