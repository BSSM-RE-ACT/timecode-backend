"""요청 수·에러 집계 (관리자 운영 탭). Redis에 시간별 합계와 최근 에러만 둔다.

주소의 검색어, 요청·응답 내용, IP는 남기지 않는다. 집계가 안 돼도 요청은 그대로 처리된다.
"""

import datetime as dt
import json
import time
import traceback
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from anyio import to_thread
from redis import Redis
from redis.exceptions import RedisError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings

KEEP_DAYS = 35
MAX_ERRORS = 200
RETRY_AFTER = 10  # Redis가 안 될 때 다시 시도하기까지 (초)
ERRORS, ERROR_ID = "metrics:errors", "metrics:error-id"
_APP = Path(__file__).resolve().parents[2]

# 집계가 요청 처리를 붙잡지 않게 따로 짧게 끊는다
client: Redis = Redis.from_url(
    get_settings().redis_url,
    decode_responses=True,
    socket_connect_timeout=0.3,
    socket_timeout=0.3,
)


def now() -> dt.datetime:
    return dt.datetime.now(ZoneInfo(get_settings().tz))


def day_key(day: dt.date) -> str:
    return f"metrics:{day:%Y%m%d}"


def _message(error: BaseException | None, status: int) -> str:
    """예외 이름과 우리 코드에서 난 위치. 예외 문구에는 입력값이 섞일 수 있어 남기지 않는다."""
    if error is None:
        return f"{status} 응답"
    frames = traceback.extract_tb(error.__traceback__)
    mine = [f for f in frames if _APP in Path(f.filename).parents and ".venv" not in f.filename]
    if not mine:
        return type(error).__name__
    where = Path(mine[-1].filename).relative_to(_APP)
    return f"{type(error).__name__} ({where}:{mine[-1].lineno})"


def record(path: str, status: int, error: BaseException | None) -> None:
    at = now()
    key = day_key(at.date())
    pipe = client.pipeline(transaction=False)
    pipe.hincrby(key, f"{at.hour}:requests", 1)
    if status == 429:
        pipe.hincrby(key, f"{at.hour}:rate_limited", 1)
    if status >= 500:
        pipe.hincrby(key, f"{at.hour}:errors", 1)
        item = {
            "id": client.incr(ERROR_ID),
            "created_at": at.isoformat(timespec="seconds"),
            "path": path[:200],
            "message": _message(error, status),
        }
        pipe.lpush(ERRORS, json.dumps(item, ensure_ascii=False))
        pipe.ltrim(ERRORS, 0, MAX_ERRORS - 1)
        pipe.expire(ERRORS, KEEP_DAYS * 86400)
    pipe.expire(key, KEEP_DAYS * 86400)
    pipe.execute()


class MetricsMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app
        self.paused_until = 0.0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path: str = scope.get("path", "")
        # 상태 확인은 컨테이너와 운영 탭이 계속 불러서 세지 않는다
        if (
            scope["type"] != "http"
            or not path.startswith("/api/")
            or path.startswith("/api/health")
        ):
            await self.app(scope, receive, send)
            return
        status = 500

        async def watch(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, watch)
        except Exception as error:
            await self._record(path, 500, error)
            raise
        # 점검 중이라 막은 요청은 에러가 아니다 (app.main의 ServiceError 처리)
        expected = scope.get("state", {}).get("expected_error", False)
        await self._record(path, 200 if expected else status, None)

    async def _record(self, path: str, status: int, error: BaseException | None) -> None:
        if time.monotonic() < self.paused_until:
            return
        try:
            await to_thread.run_sync(record, path, status, error)
        except RedisError:
            self.paused_until = time.monotonic() + RETRY_AFTER


# ---------- 조회 ----------
def read_hours(start: dt.date, end: dt.date) -> list[dict[str, int]]:
    """0~23시별 합계."""
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    pipe = client.pipeline(transaction=False)
    for day in days:
        pipe.hgetall(day_key(day))
    hours = [{"requests": 0, "errors": 0, "rate_limited": 0} for _ in range(24)]
    for counts in pipe.execute():
        for name, count in counts.items():
            hour, _, kind = name.partition(":")
            hours[int(hour)][kind] += int(count)
    return hours


def read_errors(limit: int) -> list[dict[str, Any]]:
    rows: Any = client.lrange(ERRORS, 0, limit - 1)
    return [json.loads(row) for row in rows]
