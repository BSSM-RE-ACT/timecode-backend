"""비로그인 요청 제한 (8장, IP별 분당 횟수)."""

import math

from fastapi import HTTPException, Request
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.redis import redis_client

WINDOW_MS = 60_000
RATE_LIMIT = """
local count = redis.call('INCR', KEYS[1])
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {count, ttl}
"""


def limit_anonymous(request: Request, scope: str, per_min: int | None = None) -> None:
    """per_min을 비우면 조회용 기본 한도."""
    # Uvicorn sets request.client from proxy headers only for configured trusted peers.
    address = request.client.host if request.client else "unknown"
    try:
        count, ttl = redis_client.eval(RATE_LIMIT, 1, f"rate:{scope}:{address}", WINDOW_MS)
    except RedisError as exc:
        raise HTTPException(503, "요청 제한을 확인할 수 없습니다.") from exc
    if count > (per_min or get_settings().rate_limit_ip_per_min):
        raise HTTPException(
            429,
            "요청이 너무 많습니다. 잠시 뒤 다시 시도하세요.",
            headers={"Retry-After": str(max(1, math.ceil(ttl / 1000)))},
        )
