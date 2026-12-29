"""피드백 — 보내기는 누구나, 보기·처리는 관리자만."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from app.api.deps import DbDep, EditorDep
from app.core.rate_limit import limit_anonymous
from app.core.security import require_role
from app.models.tables import FeedbackKind
from app.schemas.common import Version
from app.schemas.feedback import FeedbackCreate, FeedbackPatch, FeedbackRead
from app.services import feedback as service

PER_MIN = 30  # 학교에서는 여러 명이 IP 하나를 같이 쓴다


def limit(request: Request) -> None:
    limit_anonymous(request, "feedback", PER_MIN)


def private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/feedback", tags=["feedback"])
admin_router = APIRouter(
    prefix="/admin/feedback",
    tags=["feedback"],
    dependencies=[
        Depends(require_role("admin", "super_admin", admin_session=True)),
        Depends(private),
    ],
)


@router.post(
    "",
    status_code=204,
    dependencies=[Depends(limit)],
    responses={
        429: {"description": "요청 한도 초과"},
        503: {"description": "점검 중 또는 요청 제한 저장소 사용 불가"},
    },
)
def send_feedback(data: FeedbackCreate, db: DbDep) -> None:
    """로그인 없이 보낸다. 보낸 사람 정보는 저장하지 않는다."""
    service.create(db, data)


@admin_router.get("")
def list_feedback(
    db: DbDep,
    kind: FeedbackKind | None = None,
    done: bool | None = None,
    before_id: Annotated[int | None, Query(description="더 보기: 앞서 받은 마지막 id")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[FeedbackRead]:
    """최신순."""
    return service.list_feedback(db, kind=kind, done=done, before_id=before_id, limit=limit)


@admin_router.patch("/{feedback_id}", responses={409: {"description": "동시 수정"}})
def update_feedback(
    feedback_id: int, data: FeedbackPatch, db: DbDep, user: EditorDep
) -> FeedbackRead:
    return service.set_done(db, feedback_id, data, user.id)


@admin_router.delete(
    "/{feedback_id}", status_code=204, responses={409: {"description": "동시 수정"}}
)
def delete_feedback(
    feedback_id: int, version: Annotated[Version, Query()], db: DbDep, user: EditorDep
) -> None:
    service.remove(db, feedback_id, version, user.id)
