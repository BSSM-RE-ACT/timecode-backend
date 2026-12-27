"""백업·복구 테스트 요청. 실제 작업은 백업 컨테이너(deploy/backup.sh)가 backup_runs를 보고 한다."""

import datetime as dt

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from app.models.tables import BackupKind, BackupRun
from app.services.common import ConflictError, NotFoundError, flush, write_log

PICKUP = dt.timedelta(minutes=2)  # backup.sh의 요청 유효 시간과 같아야 한다
MAX_RUN = dt.timedelta(hours=1)
_LOCK = 180018


class RestoreTest(BaseModel):
    status: str
    created_at: dt.datetime


class Backup(BaseModel):
    id: int
    kind: BackupKind
    status: str = Field(description="running·success·failed")
    size: int | None
    location: str | None
    created_at: dt.datetime
    restore_test: RestoreTest | None = Field(description="이 백업으로 한 마지막 복구 테스트")


def _status(run: BackupRun) -> str:
    """요청만 됐거나 진행 중이면 running. 백업 컨테이너가 멈춰 끝나지 않는 것은 failed."""
    limit = {"requested": PICKUP, "running": MAX_RUN}.get(run.status)
    if limit is None:
        return run.status
    return "running" if dt.datetime.now(dt.UTC) - run.created_at < limit else "failed"


def list_backups(
    db: Session, *, limit: int, offset: int = 0, backup_id: int | None = None
) -> list[Backup]:
    # 복구 테스트는 별도 행으로 쌓이고, 어느 백업인지는 파일 이름(location)으로 안다 (backup.sh)
    test, tested = aliased(BackupRun), aliased(BackupRun)
    latest = (
        select(func.max(test.id))
        .where(test.kind == BackupKind.restore_test, test.location == BackupRun.location)
        .correlate(BackupRun)
        .scalar_subquery()
    )
    q = (
        select(BackupRun, tested)
        .outerjoin(tested, tested.id == latest)
        .where(BackupRun.kind != BackupKind.restore_test)
        .order_by(BackupRun.id.desc())
    )
    if backup_id is not None:
        q = q.where(BackupRun.id == backup_id)
    return [
        Backup(
            id=run.id,
            kind=run.kind,
            status=_status(run),
            size=run.size,
            location=run.location,
            created_at=run.created_at,
            restore_test=result
            and RestoreTest(status=_status(result), created_at=result.created_at),
        )
        for run, result in db.execute(q.limit(limit).offset(offset))
    ]


def _request(db: Session, run: BackupRun, user_id: int) -> None:
    db.execute(select(func.pg_advisory_xact_lock(_LOCK)))
    active = db.scalars(select(BackupRun).where(BackupRun.status.in_(("requested", "running"))))
    if any(_status(x) == "running" for x in active):
        raise ConflictError("이미 진행 중인 백업이나 복구 테스트가 있습니다")
    db.add(run)
    flush(db)
    write_log(
        db,
        entity="backup_runs",
        entity_id=run.id,
        action="request",
        user_id=user_id,
        after={"kind": run.kind.value, "location": run.location},
    )
    flush(db, commit=True)


def request_backup(db: Session, user_id: int) -> Backup:
    run = BackupRun(kind=BackupKind.manual, status="requested")
    _request(db, run, user_id)
    return list_backups(db, limit=1, backup_id=run.id)[0]


def request_restore_test(db: Session, backup_id: int, user_id: int) -> Backup:
    backup = db.get(BackupRun, backup_id)
    if backup is None or backup.kind == BackupKind.restore_test:
        raise NotFoundError("백업을 찾을 수 없습니다")
    if backup.status != "success" or backup.location is None:
        raise ConflictError("성공한 백업만 복구 테스트를 할 수 있습니다")
    run = BackupRun(
        kind=BackupKind.restore_test,
        status="requested",
        size=backup.size,
        location=backup.location,
    )
    _request(db, run, user_id)
    return list_backups(db, limit=1, backup_id=backup_id)[0]
