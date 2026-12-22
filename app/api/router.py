from fastapi import APIRouter

from app.api.routes import base_slots, board, changes, compare, free, health, warnings

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(base_slots.router)
api_router.include_router(changes.router)
api_router.include_router(board.router)
api_router.include_router(free.router)
api_router.include_router(compare.router)
api_router.include_router(warnings.router)
# TODO: timetable, auth, admin 라우터를 여기에 추가
