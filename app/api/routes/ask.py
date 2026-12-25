import datetime as dt
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request, Response

from app.api.deps import DbDep, ViewerDep
from app.api.routes.assistant import need_model
from app.api.routes.timetable import ERRORS, own_teacher_ids
from app.core.config import get_settings
from app.core.rate_limit import limit_anonymous
from app.schemas.ask import AskAnswer, AskQuestion
from app.services import ask as service

router = APIRouter(prefix="/ask", tags=["timetable"])


@router.post(
    "",
    responses={
        429: ERRORS[429],
        503: {"description": "학습된 모델이 없거나 요청 제한 저장소 사용 불가"},
    },
)
def ask(
    data: AskQuestion, request: Request, response: Response, db: DbDep, viewer: ViewerDep
) -> AskAnswer:
    """말로 물어본 것을 시간표에서 찾아 답한다. 누구나 쓸 수 있고 질문은 저장하지 않는다."""
    if viewer is None:
        limit_anonymous(request, "ask")
    need_model("sentence")
    response.headers["Cache-Control"] = "private, no-store"
    own = own_teacher_ids(db, viewer) if viewer and "teacher" in viewer.roles else []
    return service.answer(
        db,
        data.text,
        dt.datetime.now(ZoneInfo(get_settings().tz)).date(),
        staff=viewer is not None,
        my_class=data.my_class,
        my_teacher=own[0] if len(own) == 1 else None,
    )
