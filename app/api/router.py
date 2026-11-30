from fastapi import APIRouter

from app.api.routes import health, auth

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(auth.router)
# TODO: timetable, auth, admin 라우터를 여기에 추가
