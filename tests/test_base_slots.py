from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import ChangeLog

URL = "/api/base-slots"


def _payload(seed: SimpleNamespace, **over: object) -> dict[str, object]:
    return {
        "term_id": seed.term.id,
        "weekday": 1,
        "period_number": 2,
        "subject_id": seed.math.id,
        "effective_from": "2099-03-02",
        "group_ids": [seed.g1.id, seed.g2.id],
        "teacher_ids": [seed.t1.id],
        **over,
    }


def test_crud_flow(client: TestClient, seed: SimpleNamespace, db: Session) -> None:
    # 생성 (합반 2개 그룹 + 교사 1명)
    res = client.post(URL, json=_payload(seed))
    assert res.status_code == 201, res.text
    slot = res.json()
    assert slot["version"] == 1
    assert slot["group_ids"] == sorted([seed.g1.id, seed.g2.id])
    assert slot["teacher_ids"] == [seed.t1.id]

    # 단건·목록 조회 (그룹·교사 필터)
    assert client.get(f"{URL}/{slot['id']}").json() == slot
    assert [s["id"] for s in client.get(URL, params={"group_id": seed.g2.id}).json()] == [
        slot["id"]
    ]
    assert client.get(URL, params={"teacher_id": seed.t2.id}).json() == []

    # 수정: 과목·교사 교체, version 증가
    res = client.patch(
        f"{URL}/{slot['id']}",
        json={"version": 1, "subject_id": seed.korean.id, "teacher_ids": [seed.t2.id]},
    )
    assert res.status_code == 200, res.text
    updated = res.json()
    assert (updated["version"], updated["subject_id"]) == (2, seed.korean.id)
    assert updated["teacher_ids"] == [seed.t2.id]
    assert updated["group_ids"] == slot["group_ids"]  # 안 보낸 건 그대로

    # 옛 version으로 수정하면 409
    assert client.patch(f"{URL}/{slot['id']}", json={"version": 1, "weekday": 3}).status_code == 409

    # 삭제
    assert client.delete(f"{URL}/{slot['id']}").status_code == 204
    assert client.get(f"{URL}/{slot['id']}").status_code == 404

    actions = db.scalars(
        select(ChangeLog.action).where(
            ChangeLog.entity == "base_slot", ChangeLog.entity_id == slot["id"]
        )
    ).all()
    assert sorted(actions) == ["create", "delete", "update"]


def test_validation(client: TestClient, seed: SimpleNamespace) -> None:
    assert client.post(URL, json=_payload(seed, weekday=6)).status_code == 422
    assert client.post(URL, json=_payload(seed, period_number=99)).status_code == 422
    assert client.post(URL, json=_payload(seed, group_ids=[])).status_code == 422
    res = client.post(URL, json=_payload(seed, effective_to="2099-03-01"))
    assert res.status_code == 422
    # 없는 과목 참조
    res = client.post(URL, json=_payload(seed, subject_id=999_999))
    assert res.status_code == 409
    assert "참조" in res.json()["detail"]


def test_permissions(anon: TestClient, teacher_client: TestClient, seed: SimpleNamespace) -> None:
    assert teacher_client.post(URL, json=_payload(seed)).status_code == 403
    assert teacher_client.get(URL).status_code == 200  # 조회는 누구나


def test_anonymous(anon: TestClient) -> None:
    assert anon.get(URL).status_code == 200
    assert anon.post(URL, json={}).status_code in (401, 422)
    assert anon.delete(f"{URL}/1").status_code == 401
