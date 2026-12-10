"""서비스 공통: 도메인 에러, DB 저장, 변경 이력 기록."""

from typing import Any

from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.tables import ChangeLog, WriteSource


class ServiceError(Exception):
    status_code = 400

    def __init__(self, detail: str, **extra: Any):
        super().__init__(detail)
        self.detail = detail
        self.extra = extra  # 응답 본문에 detail과 함께 담긴다 (JSON으로 바꿀 수 있는 값만)


class NotFoundError(ServiceError):
    status_code = 404


class ConflictError(ServiceError):
    status_code = 409


class InvalidError(ServiceError):
    status_code = 422


# PostgreSQL 에러 코드 → 사용자 메시지
_PG_ERRORS: dict[str, tuple[type[ServiceError], str]] = {
    "23502": (InvalidError, "필수 값이 비어 있습니다"),
    "23503": (ConflictError, "없는 항목을 참조하거나, 다른 데이터가 참조 중입니다"),
    "23505": (ConflictError, "이미 존재하는 값입니다"),
}


def flush(db: Session, *, commit: bool = False) -> None:
    """flush/commit 하다 DB 제약에 걸리면 롤백하고 ServiceError로 바꾼다."""
    try:
        db.commit() if commit else db.flush()
    except IntegrityError as e:
        db.rollback()
        code = getattr(e.orig, "sqlstate", None)
        err, msg = _PG_ERRORS.get(code or "", (ConflictError, "데이터 제약 조건 위반"))
        raise err(msg) from e


def write_log(
    db: Session,
    *,
    entity: str,
    entity_id: int,
    action: str,
    user_id: int,
    before: BaseModel | None = None,
    after: BaseModel | None = None,
) -> None:
    """change_logs에 한 줄 기록 (되돌리기·감사용)."""

    def dump(m: BaseModel | None) -> dict[str, Any] | None:
        return m.model_dump(mode="json") if m else None

    db.add(
        ChangeLog(
            entity=entity,
            entity_id=entity_id,
            action=action,
            before=dump(before),
            after=dump(after),
            user_id=user_id,
            source=WriteSource.web,
        )
    )
