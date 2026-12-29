"""사용자 피드백 저장과 관리자 처리."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import Feedback, FeedbackKind
from app.schemas.feedback import FeedbackCreate, FeedbackPatch, FeedbackRead
from app.services.common import ConflictError, NotFoundError, flush, write_log


def create(db: Session, data: FeedbackCreate) -> None:
    """로그인 없이 쓰므로 ChangeLog(사용자 필수)는 남기지 않는다."""
    values = data.model_dump()
    values["situation"] = data.situation or None
    values["expected"] = data.expected or None
    db.add(Feedback(**values))
    flush(db, commit=True)


def list_feedback(
    db: Session,
    *,
    kind: FeedbackKind | None = None,
    done: bool | None = None,
    before_id: int | None = None,
    limit: int = 50,
) -> list[FeedbackRead]:
    """최신순."""
    q = select(Feedback).order_by(Feedback.id.desc()).limit(limit)
    if kind is not None:
        q = q.where(Feedback.kind == kind)
    if done is not None:
        q = q.where(Feedback.done == done)
    if before_id is not None:
        q = q.where(Feedback.id < before_id)
    return [FeedbackRead.model_validate(row) for row in db.scalars(q)]


def _open(db: Session, feedback_id: int, version: int) -> Feedback:
    row = db.get(Feedback, feedback_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise NotFoundError("이미 지워졌거나 없는 피드백입니다")
    if row.version != version:
        raise ConflictError("다른 사람이 먼저 수정했습니다. 새로고침한 뒤 다시 시도하세요")
    return row


def _state(row: Feedback) -> dict[str, object]:
    """이력에는 본문을 남기지 않는다. 개인정보가 적힌 글을 지우면 정말 없어져야 한다."""
    return {"kind": row.kind.value, "done": row.done, "version": row.version}


def set_done(db: Session, feedback_id: int, data: FeedbackPatch, user_id: int) -> FeedbackRead:
    row = _open(db, feedback_id, data.version)
    before = _state(row)
    row.done = data.done
    row.version += 1
    write_log(
        db,
        entity="feedbacks",
        entity_id=row.id,
        action="update",
        user_id=user_id,
        before=before,
        after=_state(row),
    )
    flush(db)
    result = FeedbackRead.model_validate(row)
    flush(db, commit=True)
    return result


def remove(db: Session, feedback_id: int, version: int, user_id: int) -> None:
    row = _open(db, feedback_id, version)
    write_log(
        db,
        entity="feedbacks",
        entity_id=row.id,
        action="delete",
        user_id=user_id,
        before=_state(row),
    )
    db.delete(row)
    flush(db, commit=True)
