from fastapi import APIRouter

from app.api.routes import base_slots, changes, health

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(base_slots.router)
api_router.include_router(changes.router)
# TODO: timetable, auth, admin 라우터를 여기에 추가
