"""운영 탭의 지금 백업·복구 테스트 요청."""

import datetime as dt

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import BackupKind, BackupRun, ChangeLog
from tests.test_ops import ROOT, operator  # noqa: F401

URL = f"{ROOT}/backups"


def ago(**kw: int) -> dt.datetime:
    return dt.datetime.now(dt.UTC) - dt.timedelta(**kw)


def test_backup(operator: TestClient, db: Session) -> None:  # noqa: F811
    res = operator.post(URL)
    assert res.status_code == 202, res.text
    assert (res.json()["kind"], res.json()["status"]) == ("manual", "running")
    assert db.scalar(select(BackupRun.status)) == "requested"
    assert operator.post(URL).status_code == 409
    log = db.scalars(select(ChangeLog)).one()
    assert (log.entity, log.action, log.entity_id) == ("backup_runs", "request", res.json()["id"])


def test_restore_test(operator: TestClient, db: Session) -> None:  # noqa: F811
    good = BackupRun(kind=BackupKind.auto, status="success", size=10, location="a.dump")
    bad = BackupRun(kind=BackupKind.auto, status="failed", location="b.dump")
    db.add_all([good, bad])
    db.commit()
    assert operator.post(f"{URL}/{bad.id}/restore-test").status_code == 409
    assert operator.post(f"{URL}/0/restore-test").status_code == 404
    res = operator.post(f"{URL}/{good.id}/restore-test")
    assert res.status_code == 202, res.text
    assert (res.json()["id"], res.json()["restore_test"]["status"]) == (good.id, "running")
    test = db.scalars(select(BackupRun).order_by(BackupRun.id.desc())).first()
    assert test is not None and test.location == "a.dump"
    assert operator.post(URL).status_code == 409
    assert operator.post(f"{URL}/{test.id}/restore-test").status_code == 404


def test_stuck_work_is_failed(operator: TestClient, db: Session) -> None:  # noqa: F811
    """백업 컨테이너가 멈춰 있어도 다시 누를 수 있다."""
    db.add_all(
        [
            BackupRun(kind=BackupKind.manual, status="running", created_at=ago(minutes=61)),
            BackupRun(kind=BackupKind.manual, status="requested", created_at=ago(minutes=3)),
        ]
    )
    db.commit()
    assert [b["status"] for b in operator.get(URL).json()] == ["failed", "failed"]
    assert operator.post(URL).status_code == 202


def test_denied(client: TestClient) -> None:
    assert client.post(URL).status_code == 403
    assert client.post(f"{URL}/1/restore-test").status_code == 403
    assert client.get(f"{ROOT}/metrics").status_code == 403
    assert client.get(f"{ROOT}/errors").status_code == 403
