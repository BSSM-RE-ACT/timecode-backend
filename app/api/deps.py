from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import CurrentUser, require_role

DbDep = Annotated[Session, Depends(get_db)]
# 시간표 쓰기 권한
EditorDep = Annotated[
    CurrentUser, Depends(require_role("admin", "super_admin", admin_session=True))
]
