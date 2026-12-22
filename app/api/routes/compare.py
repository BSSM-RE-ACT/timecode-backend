from fastapi import APIRouter

from app.api.deps import DateRangeDep, DbDep, ViewerDep
from app.schemas.compare import CellDiff
from app.services import compare as service

router = APIRouter(prefix="/timetable", tags=["timetable"])


@router.get("/compare")
def compare(
    db: DbDep,
    dates: DateRangeDep,
    viewer: ViewerDep,
    group_id: int | None = None,
    teacher_id: int | None = None,
) -> list[CellDiff]:
    """기본 시간표와 달라진 칸만 (날짜·교시 순). 비로그인 조회 가능 (memo 제외).

    group_id를 주면 그 반에 속한 분반·이동수업까지 포함한다.
    """
    diffs = service.compare(db, *dates, group_id=group_id, teacher_id=teacher_id)
    return diffs if viewer else [d.model_copy(update={"memo": None}) for d in diffs]
