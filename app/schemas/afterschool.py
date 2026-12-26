"""방과후 강좌 (명세 14장). 한 묶음 = 두 교시이고, 저장·변경은 언제나 묶음 단위다."""

import datetime as dt
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from app.models.tables import ChangeType
from app.schemas.common import BlockNumber, Version, Weekday
from app.schemas.timetable import NamedItem

CourseName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Grade = Annotated[int, Field(ge=1, le=3)]


class SessionWrite(BaseModel):
    """강좌가 열리는 요일·시간 하나."""

    weekday: Weekday
    block: BlockNumber
    effective_from: dt.date
    effective_to: dt.date
    teacher_ids: list[int] = Field(default_factory=list, max_length=10)
    room_id: int | None = None


class CourseWrite(BaseModel):
    term_id: int
    name: CourseName
    grade: Grade | None = Field(None, description="비면 전 학년")
    sessions: list[SessionWrite] = Field(min_length=1, max_length=50)


class CourseUpdate(CourseWrite):
    revision: str = Field(description="조회한 값을 그대로 보낸다. 그사이 바뀌었으면 409")


class SessionRead(BaseModel):
    weekday: Weekday
    block: BlockNumber
    effective_from: dt.date
    effective_to: dt.date | None
    teachers: list[NamedItem]
    room: NamedItem | None


class CourseRead(BaseModel):
    id: int = Field(description="그룹 id. 시간표 조회의 groups에 넣는다")
    term_id: int
    name: str
    grade: int | None = Field(description="비면 전 학년")
    revision: str
    sessions: list[SessionRead]


BlockChangeType = Literal[ChangeType.cancel, ChangeType.substitute, ChangeType.room]


class BlockChangeCreate(BaseModel):
    """휴강·보강·교실변경. 두 교시에 같은 변경이 함께 저장된다."""

    date: dt.date
    block: BlockNumber
    group_id: int = Field(description="강좌 id")
    type: BlockChangeType
    teacher_id: int | None = Field(None, description="팀티칭에서 빠지는 교사. 비면 모두 바뀐다")
    new_teacher_id: int | None = Field(None, description="type=substitute(보강)이면 필수")
    room_id: int | None = Field(None, description="type=room(교실변경)이면 필수")
    memo: str | None = None


class BlockChangeUpdate(BlockChangeCreate):
    """전체를 보낸다."""

    version: Version
