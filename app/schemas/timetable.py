import datetime as dt

from pydantic import BaseModel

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
    cells: list[TimetableCell]


class TimetableRead(BaseModel):
    start_date: dt.date
    end_date: dt.date
    days: list[TimetableDay]
