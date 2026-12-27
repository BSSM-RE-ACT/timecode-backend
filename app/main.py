import os
import time

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.router import api_router
from app.core.config import get_settings
from app.core.metrics import MetricsMiddleware
from app.core.sentry import init_sentry
from app.services.common import ServiceError

settings = get_settings()

os.environ["TZ"] = settings.tz
time.tzset()

init_sentry(settings)

app = FastAPI(
    title="TimeCode API",
    version="0.1.0",
    description="BSSM 시간표 서비스 타임코드 API",
    # 운영: timecode.bssm.dev/api — 터널이 경로를 그대로 넘기므로 앱이 /api 아래에서 동작
    docs_url="/api/docs",
    redoc_url=None,
    openapi_url="/api/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["ETag"],
)

if settings.env != "test":
    app.add_middleware(MetricsMiddleware)

app.include_router(api_router, prefix="/api")


@app.exception_handler(ServiceError)
def handle_service_error(request: Request, exc: ServiceError) -> JSONResponse:
    request.state.expected_error = True  # 에러 통계에서 뺀다
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail, **exc.extra})
