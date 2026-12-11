from fastapi import APIRouter

from app.api.routes import auth, base_slots, changes, health, timetable

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(auth.router)
api_router.include_router(auth.admin_router)
api_router.include_router(base_slots.router)
api_router.include_router(changes.router)
api_router.include_router(timetable.router)
# TODO: admin 라우터를 여기에 추가
