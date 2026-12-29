"""교직원 한 사람 = 수업하는 교사(teachers) + 로그인 명단(rosters) + 관리 권한(users.roles)."""

import datetime as dt
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.models.tables import RosterKind
from app.schemas.common import Version
from app.schemas.master import Email, Name

Level = Literal["none", "admin", "super_admin"]


class StaffWrite(BaseModel):
    name: Name
    email: Email | None = Field(None, description="비면 로그인할 수 없다. 직원은 필수")
    kind: RosterKind
    subjects: list[Name] = Field([], description="담당 과목. 교사만")

    @field_validator("email", mode="before")
    @classmethod
    def blank_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value


class StaffVersions(BaseModel):
    """조회한 값을 그대로 보낸다. 없던 항목은 null."""

    teacher_version: Version | None = None
    roster_version: Version | None = None


class StaffEdit(StaffWrite, StaffVersions):
    pass


class StaffRead(StaffVersions):
    key: str = Field(description="수정·삭제할 때 쓰는 값. 교사면 t{id}, 명단만 있으면 r{id}")
    teacher_id: int | None
    roster_id: int | None
    name: str
    email: str | None
    kind: RosterKind | None = Field(description="명단에 없는 루트 관리자는 null")
    subjects: list[str]
    level: Level
    root: bool = Field(description="환경변수 루트 관리자. 권한을 바꿀 수 없다")
    logged_in: bool
    last_login_at: dt.datetime | None


class LevelWrite(BaseModel):
    level: Level
