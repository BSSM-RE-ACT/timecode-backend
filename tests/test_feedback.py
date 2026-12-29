import pytest
from sqlalchemy import select

from app.api.routes.feedback import PER_MIN
from app.core import rate_limit
from app.models.tables import ChangeLog, Feedback, SystemSetting

URL = "/api/feedback"
ADMIN = "/api/admin/feedback"
BUG = {
    "kind": "bug",
    "page": "weekly",
    "situation": "2학년 3반 다음 주 시간표를 열었어요",
    "detail": "수요일 4교시가 빈칸으로 나왔어요",
    "expected": "원래 있는 국어 수업이 보여야 해요",
}


@pytest.fixture(autouse=True)
def requests(monkeypatch):
    state = {"count": 1}
    monkeypatch.setattr(
        rate_limit.redis_client, "eval", lambda *args: [state["count"], rate_limit.WINDOW_MS]
    )
    return state


def test_send_without_login(anon, db):
    assert anon.post(URL, json=BUG).status_code == 204
    idea = {"kind": "idea", "page": "today", "detail": BUG["detail"], "expected": BUG["expected"]}
    assert anon.post(URL, json=idea).status_code == 204
    etc = {"kind": "etc", "page": "other", "detail": BUG["detail"]}
    assert anon.post(URL, json=etc).status_code == 204
    rows = db.scalars(select(Feedback).order_by(Feedback.id)).all()
    assert [(r.kind, r.situation, r.done) for r in rows] == [
        ("bug", BUG["situation"], False),
        ("idea", None, False),
        ("etc", None, False),
    ]


@pytest.mark.parametrize(
    "bad",
    [
        {"situation": ""},
        {"detail": "안 돼요"},
        {"detail": "ㅋ" * 20},
        {"detail": " " * 5 + "안 돼요" + " " * 20},
        {"expected": "가" * 1001},
        {"page": "nowhere"},
        {"name": "홍길동"},
    ],
)
def test_reject_careless_or_unknown(anon, db, bad):
    assert anon.post(URL, json=BUG | bad).status_code == 422
    assert db.scalar(select(Feedback)) is None


def test_limit_and_maintenance(anon, db, requests):
    requests["count"] = PER_MIN + 1
    assert anon.post(URL, json=BUG).status_code == 429
    requests["count"] = PER_MIN
    db.add(SystemSetting(key="maintenance", value={"enabled": True}))
    db.commit()
    assert anon.post(URL, json=BUG).status_code == 503
    assert db.scalar(select(Feedback)) is None


def test_only_admin_reads(anon):
    assert anon.get(ADMIN).status_code in (401, 403)
    assert anon.patch(f"{ADMIN}/1", json={"done": True, "version": 1}).status_code in (401, 403)
    assert anon.delete(f"{ADMIN}/1?version=1").status_code in (401, 403)


def test_admin_flow(client, db):
    for _ in range(3):
        client.post(URL, json=BUG)
    res = client.get(ADMIN)
    assert res.headers["cache-control"] == "no-store"
    first, second, third = res.json()
    assert [r["id"] for r in client.get(ADMIN, params={"before_id": first["id"]}).json()] == [
        second["id"],
        third["id"],
    ]
    url = f"{ADMIN}/{first['id']}"
    changed = client.patch(url, json={"done": True, "version": 1})
    assert (changed.json()["done"], changed.json()["version"]) == (True, 2)
    assert client.patch(url, json={"done": False, "version": 1}).status_code == 409
    assert [r["id"] for r in client.get(ADMIN, params={"done": True}).json()] == [first["id"]]
    assert client.get(ADMIN, params={"kind": "idea"}).json() == []

    assert client.delete(url, params={"version": 1}).status_code == 409
    assert client.delete(url, params={"version": 2}).status_code == 204
    assert client.delete(url, params={"version": 2}).status_code == 404
    logs = db.scalars(
        select(ChangeLog).where(ChangeLog.entity == "feedbacks").order_by(ChangeLog.id)
    ).all()
    assert [log.action for log in logs] == ["update", "delete"]
    # 지운 글의 본문이 이력에 남지 않는다
    assert all(BUG["detail"] not in str((log.before, log.after)) for log in logs)
