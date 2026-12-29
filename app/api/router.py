from fastapi import APIRouter, Depends, Request

from app.api.deps import DbDep
from app.api.routes import (
    afterschool,
    ask,
    assistant,
    auth,
    base_slots,
    board,
    changes,
    compare,
    feedback,
    free,
    health,
    history,
    imports,
    master,
    ops,
    staff,
    subscriptions,
    targets,
    timetable,
    warnings,
)
from app.services.maintenance import require_writable


def guard(request: Request, db: DbDep):
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        require_writable(db)


writes = [Depends(guard)]
api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(auth.router)
api_router.include_router(auth.admin_router)
api_router.include_router(base_slots.router, dependencies=writes)
api_router.include_router(changes.router, dependencies=writes)
api_router.include_router(master.router, dependencies=writes)
api_router.include_router(staff.router, dependencies=writes)
api_router.include_router(afterschool.router, dependencies=writes)
api_router.include_router(timetable.router)
api_router.include_router(targets.router)
api_router.include_router(ask.router)
api_router.include_router(imports.router)
api_router.include_router(history.router, dependencies=writes)
api_router.include_router(ops.router)
api_router.include_router(ops.public)
api_router.include_router(subscriptions.router, dependencies=writes)
api_router.include_router(feedback.router, dependencies=writes)
api_router.include_router(feedback.admin_router, dependencies=writes)
api_router.include_router(board.router)
api_router.include_router(free.router)
api_router.include_router(compare.router)
api_router.include_router(warnings.router)
api_router.include_router(assistant.router)
