import datetime as dt
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.models.tables import FeedbackKind
from app.schemas.common import Version

MIN_LENGTH = 10
MIN_LETTERS = 5  # 'ㅋㅋㅋㅋㅋㅋㅋㅋㅋㅋ' 같은 글을 막는다

Page = Literal[
    "today", "weekly", "teachers", "rooms", "compare", "ask", "free", "me", "login", "other"
]
Answer = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]

# 종류마다 꼭 답해야 하는 질문
REQUIRED: dict[FeedbackKind, tuple[str, ...]] = {
    FeedbackKind.bug: ("situation", "detail", "expected"),
    FeedbackKind.idea: ("detail", "expected"),
    FeedbackKind.etc: ("detail",),
}


def is_detailed(text: str) -> bool:
    return len(text) >= MIN_LENGTH and len(set("".join(text.split()))) >= MIN_LETTERS


class FeedbackCreate(BaseModel):
    """필수 질문: bug=situation·detail·expected, idea=detail·expected, etc=detail.

    필수 질문의 답은 10자 이상, 서로 다른 글자 5개 이상이어야 한다.
    """

    model_config = ConfigDict(extra="forbid")

    kind: FeedbackKind
    page: Page = Field(description="어느 화면에 대한 피드백인지")
    situation: Answer = Field(default="", description="무엇을 하던 중이었는지")
    detail: Answer = Field(description="생긴 일이나 불편한 점")
    expected: Answer = Field(default="", description="바라는 모습")

    @model_validator(mode="after")
    def check_detailed(self) -> Self:
        if not all(is_detailed(getattr(self, name)) for name in REQUIRED[self.kind]):
            raise ValueError("질문마다 10자 이상으로 자세히 적어 주세요")
        return self


class FeedbackRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: FeedbackKind
    page: str
    situation: str | None
    detail: str
    expected: str | None
    done: bool = Field(description="관리자가 처리했다고 표시했는지")
    version: int
    created_at: dt.datetime


class FeedbackPatch(BaseModel):
    done: bool
    version: Version
