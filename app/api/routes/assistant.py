import datetime as dt
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, HTTPException, Response, UploadFile, status

from app.ai.model import WEIGHTS
from app.api.deps import DbDep, EditorDep
from app.core.config import get_settings
from app.schemas.assistant import AssistantAsk, AssistantDrafts, NoticeRead, SheetExport, SheetFit
from app.services import assistant, sheet_fit
from app.services.timetable_xlsx import MAX_FILE_BYTES

router = APIRouter(prefix="/admin/assistant", tags=["admin assistant"])
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def need_model(name: str) -> None:
    if not (WEIGHTS / f"{name}.npz").exists():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "AI 모델이 아직 학습되지 않았습니다"
        )


@router.post("/drafts", responses={503: {"description": "학습된 모델이 없음"}})
def drafts(data: AssistantAsk, db: DbDep, editor: EditorDep) -> AssistantDrafts:
    """말로 적은 변경(여러 줄 가능) → 줄마다 초안. 저장하지 않는다."""
    need_model("sentence")
    today = dt.datetime.now(ZoneInfo(get_settings().tz)).date()
    return assistant.drafts(db, data.text, today)


@router.get("/notice")
def notice(date: dt.date, db: DbDep, editor: EditorDep) -> NoticeRead:
    """그날 저장된 변경으로 쓴 안내문. 모델을 쓰지 않는다."""
    return assistant.notice(db, date)


@router.post("/sheet", responses={503: {"description": "학습된 모델이 없음"}})
def fit_sheet(file: Annotated[UploadFile, File()], db: DbDep, editor: EditorDep) -> SheetFit:
    """다른 모양의 시간표 엑셀 → 기본시간표 양식의 줄들. 저장하지 않는다."""
    need_model("cell")
    return sheet_fit.fit(db, file.file.read(MAX_FILE_BYTES + 1))


@router.post(
    "/sheet/export",
    response_class=Response,
    responses={200: {"content": {XLSX: {"schema": {"type": "string", "format": "binary"}}}}},
)
def export_sheet(data: SheetExport, editor: EditorDep) -> Response:
    """확인한 줄들 → 양식 xlsx. /admin/import/dry-run과 commit에 그대로 올린다."""
    return Response(
        sheet_fit.export(data),
        media_type=XLSX,
        headers={"Content-Disposition": 'attachment; filename="timetable.xlsx"'},
    )
