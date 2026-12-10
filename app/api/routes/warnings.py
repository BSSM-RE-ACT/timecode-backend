from fastapi import APIRouter

from app.api.deps import DateRangeDep, DbDep, EditorDep
from app.schemas.issue import IssueRead
from app.services.conflict import list_issues

router = APIRouter(prefix="/warnings", tags=["warnings"])


@router.get("")
def list_warnings(db: DbDep, dates: DateRangeDep, user: EditorDep) -> list[IssueRead]:
    """기간 안의 시간표 문제 (겹침·고정 위반·적용 안 되는 변경 등). 날짜·교시 순."""
    return [IssueRead.model_validate(i) for i in list_issues(db, *dates)]
