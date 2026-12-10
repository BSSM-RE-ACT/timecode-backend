from types import SimpleNamespace

from fastapi.testclient import TestClient

URL = "/api/changes"


def _payload(seed: SimpleNamespace, **over: object) -> dict[str, object]:
    return {
        "date": "2099-03-10",
        "period_number": 3,
        "scope": "group",
        "group_id": seed.g1.id,
        "type": "substitute",
        "teacher_id": seed.t1.id,
        "new_teacher_id": seed.t2.id,
        **over,
    }


def test_crud_flow(client: TestClient, seed: SimpleNamespace) -> None:
    res = client.post(URL, json=_payload(seed, memo="출장"))
    assert res.status_code == 201, res.text
    change = res.json()
    assert (change["version"], change["created_by"], change["source"]) == (1, seed.admin.id, "web")

    # 종일 휴강 하나 더
    other = client.post(
        URL, json={"date": "2099-03-12", "scope": "all", "type": "cancel", "memo": "개교기념일"}
    ).json()

    assert client.get(f"{URL}/{change['id']}").json() == change
    in_range = client.get(URL, params={"date_from": "2099-03-01", "date_to": "2099-03-31"}).json()
    assert [c["id"] for c in in_range] == [change["id"], other["id"]]
    only_cancel = client.get(URL, params={"type": "cancel", "date_from": "2099-03-01"}).json()
    assert [c["id"] for c in only_cancel] == [other["id"]]

    res = client.patch(f"{URL}/{change['id']}", json={"version": 1, "period_number": 4})
    assert res.status_code == 200, res.text
    assert (res.json()["version"], res.json()["period_number"]) == (2, 4)
    assert (
        client.patch(f"{URL}/{change['id']}", json={"version": 1, "memo": "x"}).status_code == 409
    )

    assert client.delete(f"{URL}/{change['id']}").status_code == 204
    assert client.get(f"{URL}/{change['id']}").status_code == 404


def test_required_by_scope_and_type(client: TestClient, seed: SimpleNamespace) -> None:
    res = client.post(URL, json=_payload(seed, group_id=None))
    assert res.status_code == 422
    assert "group_id" in res.json()["detail"]
    assert client.post(URL, json=_payload(seed, new_teacher_id=None)).status_code == 422
    assert client.post(URL, json=_payload(seed, type="room")).status_code == 422
    assert (
        client.post(URL, json=_payload(seed, scope="teacher", teacher_id=None)).status_code == 422
    )

    # 수정 후 결과도 검사
    change = client.post(URL, json=_payload(seed)).json()
    res = client.patch(f"{URL}/{change['id']}", json={"version": 1, "type": "room"})
    assert res.status_code == 422


def test_permissions(teacher_client: TestClient, seed: SimpleNamespace) -> None:
    assert teacher_client.post(URL, json=_payload(seed)).status_code == 403
