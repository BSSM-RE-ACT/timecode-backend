from typing import Annotated

from pydantic import Field

from app.core.config import get_settings

Weekday = Annotated[int, Field(ge=1, le=5, description="1=월 ~ 5=금")]
PeriodNumber = Annotated[int, Field(ge=1, le=get_settings().max_period, description="교시")]
Version = Annotated[int, Field(ge=1, description="낙관적 잠금용. 조회한 값을 그대로 보낸다")]
