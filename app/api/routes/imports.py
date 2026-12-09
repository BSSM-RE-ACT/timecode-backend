from io import BytesIO
from typing import Annotated

from fastapi import APIRouter, File, Header, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError

from app.api.deps import DbDep, EditorDep
from app.core.config import get_settings
from app.services.timetable_import import ImportConflicts
from app.services.timetable_xlsx import MAX_FILE_BYTES, Issue
from app.services.workbook_import import StalePreview, commit_upload, plan_upload, upload_revision

router = APIRouter(prefix="/admin/import", tags=["admin import"])
Workbook = Annotated[UploadFile, File()]
TermCode = Annotated[str | None, Query(description="교시 시트가 속할 학기코드")]


class Violations(BaseModel):
    violations: list[Issue]


class Committed(BaseModel):
    batch_id: int
    row_counts: dict[str, int]


@router.post("/dry-run", responses={200: {"headers": {"ETag": {"schema": {"type": "string"}}}}})
def dry_run(
    file: Workbook, db: DbDep, editor: EditorDep, response: Response, term_code: TermCode = None
) -> Violations:
    content = file.file.read(MAX_FILE_BYTES + 1)
    revision = upload_revision(db, content, term_code) if len(content) <= MAX_FILE_BYTES else None
    plan = plan_upload(db, BytesIO(content), get_settings().max_period, term_code)
    if not plan.issues and revision:
        response.headers["ETag"] = f'"{revision}"'
    return Violations(violations=plan.issues)


@router.post(
    "/commit",
    response_model=Committed,
    responses={422: {"model": Violations}, 409: {"model": Violations}},
)
def commit(
    file: Workbook,
    db: DbDep,
    editor: EditorDep,
    if_match: Annotated[str, Header()],
    term_code: TermCode = None,
) -> Committed | JSONResponse:
    try:
        batch_id, counts = commit_upload(
            db,
            file.file,
            user_id=editor.id,
            max_period=get_settings().max_period,
            term_code=term_code,
            preview_revision=if_match.strip('"'),
        )
    except ImportConflicts as exc:
        return JSONResponse(
            status_code=422, content=Violations(violations=list(exc.issues)).model_dump(mode="json")
        )
    except StalePreview:
        violation = Issue(
            None, None, "stale_preview", "파일 또는 데이터가 바뀌었습니다. 다시 검증하세요."
        )
        return JSONResponse(
            status_code=409, content=Violations(violations=[violation]).model_dump(mode="json")
        )
    except IntegrityError:
        violation = Issue(None, None, "constraint", "저장 중 데이터 제약 조건과 충돌했습니다.")
        return JSONResponse(
            status_code=409, content=Violations(violations=[violation]).model_dump(mode="json")
        )
    return Committed(batch_id=batch_id, row_counts=counts)
