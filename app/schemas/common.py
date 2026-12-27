from typing import Annotated

from pydantic import Field

from app.core.config import get_settings
from app.core.periods import LAST_PERIOD

Weekday = Annotated[int, Field(ge=1, le=5, description="1=월 ~ 5=금")]
PeriodNumber = Annotated[int, Field(ge=1, le=get_settings().max_period, description="정규 교시")]
AnyPeriodNumber = Annotated[
    int, Field(ge=1, le=LAST_PERIOD, description="정규 1~7교시, 방과후 8~11교시")
]
BlockNumber = Annotated[
    int, Field(ge=1, le=2, description="1=방과후1(8·9교시), 2=방과후2(10·11교시)")
]
Version = Annotated[int, Field(ge=1, description="낙관적 잠금용. 조회한 값을 그대로 보낸다")]
