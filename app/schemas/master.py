"""기준 데이터 (학기·교시표·휴일·교사·교실·과목·학급·교직원 명단)."""

import datetime as dt
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.models.tables import RosterKind
from app.schemas.common import AnyPeriodNumber, Version

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, to_lower=True, max_length=254, pattern=r"^[^\s@]+@[^\s@]+$"
    ),
]
Clock = Annotated[dt.time, PlainSerializer(lambda t: t.strftime("%H:%M"), return_type=str)]


class Write(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="ignore")


class Patch(BaseModel):
    """보낸 필드만 바뀐다. version은 조회한 값을 그대로 보낸다."""

    version: Version


class Versioned(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    version: int


# ---------- 학기 ----------
class TermWrite(Write):
    code: Annotated[str, Field(pattern=r"^\d{4}-[12]$", examples=["2027-1"])]
    start_date: dt.date
    end_date: dt.date

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.start_date >= self.end_date:
            raise ValueError("종료일은 시작일보다 늦어야 합니다")
        return self


class TermPatch(Patch):
    code: str | None = None
    start_date: dt.date | None = None
    end_date: dt.date | None = None


class TermRead(Versioned):
    id: int
    code: str
    start_date: dt.date
    end_date: dt.date


# ---------- 교시표 ----------
class PeriodTime(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    number: AnyPeriodNumber
    start_time: Clock
    end_time: Clock

    @field_validator("start_time", "end_time")
    @classmethod
    def check_minutes(cls, value: dt.time) -> dt.time:
        if value.tzinfo or value.second or value.microsecond:
            raise ValueError("HH:MM 시각이 필요합니다")
        return value


class PeriodSetWrite(Write):
    term_id: int
    name: Name
    periods: list[PeriodTime] = Field(min_length=1)

    @field_validator("periods")
    @classmethod
    def check_periods(cls, periods: list[PeriodTime]) -> list[PeriodTime]:
        periods = sorted(periods, key=lambda p: p.number)
        for i, p in enumerate(periods):
            if p.start_time >= p.end_time:
                raise ValueError(f"{p.number}교시의 끝이 시작보다 늦어야 합니다")
            if i and p.number == periods[i - 1].number:
                raise ValueError(f"{p.number}교시가 두 번 들어 있습니다")
            if i and p.start_time < periods[i - 1].end_time:
                raise ValueError(f"{p.number}교시가 {periods[i - 1].number}교시와 겹칩니다")
        return periods


class PeriodSetPatch(Patch):
    name: Name | None = None
    periods: list[PeriodTime] | None = Field(None, description="보내면 통째로 교체")


class PeriodSetRead(Versioned):
    id: int
    term_id: int
    name: str
    periods: list[PeriodTime]


# ---------- 날짜별 ----------
class HolidayWrite(Write):
    date: dt.date
    name: Name


class HolidayPatch(Patch):
    name: Name


class HolidayRead(Versioned):
    date: dt.date
    name: str


class DayScheduleWrite(Write):
    date: dt.date
    period_set_id: int


class DaySchedulePatch(Patch):
    period_set_id: int


class DayScheduleRead(Versioned):
    date: dt.date
    period_set_id: int


# ---------- 과목·교실·학급 ----------
class SubjectWrite(Write):
    name: Name


class SubjectPatch(Patch):
    name: Name


class SubjectRead(Versioned):
    id: int
    name: str


class RoomWrite(Write):
    name: Name
    is_special: bool = False


class RoomPatch(Patch):
    name: Name | None = None
    is_special: bool | None = None


class RoomRead(Versioned):
    id: int
    name: str
    is_special: bool


ClassType = Literal["class", "major", "elective"]


class GroupWrite(Write):
    code: Name
    type: ClassType = "class"
    grade: int = Field(ge=1, le=3)
    name: Name
    home_room_id: int | None = None
    homeroom_teacher_id: int | None = Field(None, description="담임. 내 수업에서 이 반도 함께 본다")


class GroupPatch(Patch):
    code: Name | None = None
    type: ClassType | None = None
    grade: int | None = Field(None, ge=1, le=3)
    name: Name | None = None
    home_room_id: int | None = None
    homeroom_teacher_id: int | None = None


class GroupRead(Versioned):
    id: int
    code: str
    type: ClassType
    grade: int
    name: str
    home_room_id: int | None
    homeroom_teacher_id: int | None


# ---------- 교직원 ----------
class TeacherWrite(Write):
    name: Name
    roster_id: int | None = Field(None, description="연결해야 로그인한 교사가 자기 수업을 본다")
    subjects: list[Name] | None = None


class TeacherPatch(Patch):
    name: Name | None = None
    roster_id: int | None = None
    subjects: list[Name] | None = None


class TeacherRead(Versioned):
    id: int
    name: str
    roster_id: int | None
    subjects: list[str] | None


class RosterWrite(Write):
    email: Email
    name: Name
    kind: RosterKind


class RosterPatch(Patch):
    email: Email | None = None
    name: Name | None = None
    kind: RosterKind | None = None


class RosterRead(Versioned):
    id: int
    email: str
    name: str
    kind: RosterKind
    user_id: int | None = Field(description="로그인한 적이 있으면 연결된 사용자")
