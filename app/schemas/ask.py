import datetime as dt

from pydantic import BaseModel, Field

from app.services.overlay import CellStatus


class AskQuestion(BaseModel):
    text: str = Field(min_length=1, max_length=200, description="예: 1-2 내일 3교시 뭐야?")
    my_class: str | None = Field(
        None, pattern=r"^[1-3]-\d{1,2}$", description="질문에 학급이 없을 때 쓸 내 반. 예: 1-2"
    )


class AskLesson(BaseModel):
    date: dt.date
    period_number: int
    group: str
    subject: str | None
    teachers: list[str] = Field(description="비로그인이면 가린 이름")
    room: str | None
    status: CellStatus
    before: str | None = Field(None, description="바뀐 수업이면 원래 수업. 예: 수학 · 김○준")


class AskAnswer(BaseModel):
    """모두 시간표에서 찾은 값이다. answer가 null이면 questions를 보여 준다."""

    answer: str | None = None
    questions: list[str] = Field(default_factory=list, description="더 알려 줘야 하는 것")
    notes: list[str] = Field(default_factory=list)
    lessons: list[AskLesson] = Field(default_factory=list)
