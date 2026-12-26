import datetime as dt

from pydantic import BaseModel

from app.models.tables import GroupType
from app.schemas.timetable import NamedItem


class GroupItem(NamedItem):
    code: str  # 예: 1-1
    type: GroupType
    grade: int


class TeacherItem(NamedItem):
    subjects: list[str]


class RoomItem(NamedItem):
    is_special: bool


class PeriodItem(BaseModel):
    number: int
    start_time: dt.time
    end_time: dt.time
