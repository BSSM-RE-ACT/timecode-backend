"""요청 통계·최근 에러 (운영 탭)."""

import datetime as dt
import json
from collections.abc import Iterator

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import ConnectionError as RedisDown

from app.core import metrics
from app.core.config import get_settings
from app.main import handle_service_error
from app.services.common import ServiceError
from app.services.maintenance import MaintenanceActive
from tests.test_ops import ROOT, operator  # noqa: F401

KST = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime(2099, 3, 9, 10, 30, tzinfo=KST)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> Iterator[Redis]:
    """개발용 데이터와 섞이지 않게 15번 DB를 쓴다."""
    client = Redis.from_url(get_settings().redis_url, db=15, decode_responses=True)
    client.flushdb()
    monkeypatch.setattr(metrics, "client", client)
    monkeypatch.setattr(metrics, "now", lambda: NOW)
    yield client
    client.flushdb()


@pytest.fixture
def web() -> TestClient:
    app = FastAPI()
    app.add_middleware(metrics.MetricsMiddleware)
    app.add_exception_handler(ServiceError, handle_service_error)  # type: ignore[arg-type]

    @app.get("/api/status/{code}")
    def status(code: int) -> None:
        if code != 200:
            raise HTTPException(code)

    @app.get("/api/crash")
    def crash(secret: str) -> None:
        raise ValueError(secret)

    @app.get("/api/maintenance-block")
    def blocked() -> None:
        raise MaintenanceActive("점검 중")

    @app.get("/api/health")
    @app.get("/other")
    def ignored() -> None: ...

    return TestClient(app, raise_server_exceptions=False)


def test_counts(redis: Redis, web: TestClient, operator: TestClient) -> None:  # noqa: F811
    for path in ("status/200", "status/404", "status/429", "status/503", "maintenance-block"):
        web.get(f"/api/{path}")
    web.get("/api/crash", params={"secret": "비밀"})
    web.get("/api/health")
    web.get("/other")

    body = operator.get(f"{ROOT}/metrics").json()
    assert (body["requests"], body["errors"], body["rate_limited"]) == (6, 2, 1)
    assert [h["hour"] for h in body["hourly"]] == list(range(11))
    assert body["hourly"][10]["requests"] == 6

    crash, unavailable = operator.get(f"{ROOT}/errors").json()
    assert (crash["path"], unavailable["path"]) == ("/api/crash", "/api/status/503")
    assert crash["message"].startswith("ValueError (tests/test_metrics.py:")
    assert unavailable["message"] == "503 응답"
    assert "비밀" not in str(redis.lrange(metrics.ERRORS, 0, -1))
    assert crash["id"] > unavailable["id"]
    assert len(operator.get(f"{ROOT}/errors?limit=1").json()) == 1


def test_range(redis: Redis, operator: TestClient) -> None:  # noqa: F811
    for day in (7, 8, 9):
        redis.hset(metrics.day_key(dt.date(2099, 3, day)), "20:requests", day)
    params = {"from": "2099-03-07", "to": "2099-03-08"}
    body = operator.get(f"{ROOT}/metrics", params=params).json()
    assert (body["requests"], len(body["hourly"])) == (15, 24)
    params = {"from": "2099-03-09", "to": "2099-03-08"}
    assert operator.get(f"{ROOT}/metrics", params=params).status_code == 422
    assert operator.get(f"{ROOT}/metrics", params={"to": "2098-01-01"}).json()["requests"] == 0


def test_keeps_recent_errors_only(redis: Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "MAX_ERRORS", 3)
    for i in range(5):
        metrics.record(f"/api/{i}", 500, None)
    rows = [json.loads(x)["path"] for x in redis.lrange(metrics.ERRORS, 0, -1)]
    assert rows == ["/api/4", "/api/3", "/api/2"]
    assert redis.ttl(metrics.day_key(NOW.date())) > 0


def test_redis_down(web: TestClient, operator: TestClient, monkeypatch) -> None:  # noqa: F811
    """집계가 안 돼도 요청은 처리되고, 잠시 동안은 다시 시도하지 않는다."""
    tries = []

    def fail(*args: object) -> None:
        tries.append(args)
        raise RedisDown

    monkeypatch.setattr(metrics, "record", fail)
    for _ in range(3):
        assert web.get("/api/status/200").status_code == 200
    assert len(tries) == 1
    monkeypatch.setattr(metrics, "read_hours", fail)
    monkeypatch.setattr(metrics, "read_errors", fail)
    for name in ("metrics", "errors"):
        assert operator.get(f"{ROOT}/{name}").status_code == 503
