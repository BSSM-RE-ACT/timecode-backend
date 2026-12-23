from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.tables import SystemSetting
from app.services.common import ServiceError

KEY = "maintenance"


class Maintenance(BaseModel):
    enabled: StrictBool
    message: str = Field(default="", max_length=200)


class MaintenanceActive(ServiceError):
    status_code = 503


def current(db: Session) -> Maintenance:
    data = db.scalar(select(SystemSetting.value).where(SystemSetting.key == KEY))
    return Maintenance.model_validate(data) if data else Maintenance(enabled=False)


def lock(db: Session, *, exclusive=False):
    # Shared until commit for writers. An exclusive toggle waits for in-flight writes.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text(
                "SELECT pg_advisory_xact_lock(180017)"
                if exclusive
                else "SELECT pg_advisory_xact_lock_shared(180017)"
            )
        )


def require_writable(db: Session):
    lock(db)
    state = current(db)
    if state.enabled:
        raise MaintenanceActive(state.message or "점검 중입니다.")
