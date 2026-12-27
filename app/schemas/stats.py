import datetime as dt

from pydantic import BaseModel, Field


class TeacherHours(BaseModel):
    """시수. 합반은 1시간으로 센다. afterschool 말고는 모두 정규 수업만 센다."""

    teacher_id: int
    name: str
    base: int = Field(description="기본 시간표 시수")
    actual: int = Field(description="변경까지 반영한 실제 시수")
    substituted: int = Field(description="다른 교사 대신 보강한 시수")
    covered: int = Field(description="다른 교사가 대신 보강해 준 시수")
    cancelled: int = Field(description="휴강·행사로 빠진 시수")
    afterschool: int = Field(description="방과후 시수 (변경까지 반영). 한 묶음이 2시간")


class HoursRead(BaseModel):
    date_from: dt.date
    date_to: dt.date
    teachers: list[TeacherHours]
