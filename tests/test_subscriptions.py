import pytest
from sqlalchemy import select

from app.core import rate_limit
from app.models.tables import DeviceSubscription, GroupType, SystemSetting

URL = "/api/device-subscriptions"
TOKEN = "a" * 64


@pytest.fixture(autouse=True)
def requests(monkeypatch):
    """요청 제한용 Redis 대신 쓰는 횟수. 값을 바꾸면 한도 초과를 흉내 낼 수 있다."""
    state = {"count": 1}
    monkeypatch.setattr(
        rate_limit.redis_client, "eval", lambda *args: [state["count"], rate_limit.WINDOW_MS]
    )
    return state


def body(*ids):
    return {"push_token": TOKEN, "platform": "ios", "group_ids": list(ids)}


def test_replace_and_cancel(anon, db, seed):
    for _ in range(2):
        res = anon.put(URL, json=body(seed.g1.id, seed.g1.id))
        assert res.status_code == 204 and not res.content
    assert db.scalars(select(DeviceSubscription)).one().group_ids == [seed.g1.id]
    assert anon.put(URL, json=body(seed.g2.id)).status_code == 204
    db.expire_all()
    assert db.scalars(select(DeviceSubscription)).one().group_ids == [seed.g2.id]
    for _ in range(2):
        assert anon.request("DELETE", URL, json={"push_token": TOKEN}).status_code == 204
    assert db.scalar(select(DeviceSubscription)) is None


@pytest.mark.parametrize(
    "invalid",
    [
        {"email": "student@example.org"},
        {"platform": "web"},
        {"group_ids": []},
        {"group_ids": [True]},
        {"group_ids": [2147483648]},
        {"push_token": TOKEN + "@example.org"},
    ],
)
def test_reject_without_echo(anon, seed, db, invalid):
    result = anon.put(URL, json={**body(seed.g1.id), **invalid})
    assert result.status_code == 422
    assert TOKEN not in result.text and "example.org" not in result.text
    assert db.scalar(select(DeviceSubscription)) is None


def test_class_only_and_maintenance(anon, seed, db):
    seed.g2.type = GroupType.elective
    db.commit()
    assert anon.put(URL, json=body(seed.g1.id)).status_code == 204
    for other in (seed.g2.id, 2147483647):
        assert anon.put(URL, json=body(seed.g1.id, other)).status_code == 422
    db.add(SystemSetting(key="maintenance", value={"enabled": True}))
    db.commit()
    assert anon.put(URL, json=body(seed.g1.id)).status_code == 503
    assert anon.request("DELETE", URL, json={"push_token": TOKEN}).status_code == 503
    assert db.scalars(select(DeviceSubscription)).one().group_ids == [seed.g1.id]


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_storage_failure_hides_token(anon, seed, db, monkeypatch, method):
    from sqlalchemy.exc import SQLAlchemyError

    def fail():
        raise SQLAlchemyError(f"parameters: {TOKEN}")

    monkeypatch.setattr(db, "commit", fail)
    payload = body(seed.g1.id) if method == "PUT" else {"push_token": TOKEN}
    response = anon.request(method, URL, json=payload)
    assert response.status_code == 503
    assert TOKEN not in response.text


def test_rate_limit(anon, seed, db, requests):
    requests["count"] = rate_limit.get_settings().rate_limit_ip_per_min + 1
    response = anon.put(URL, json=body(seed.g1.id))
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert db.scalar(select(DeviceSubscription)) is None
