"""보강 후보 순서와 학습. 기록은 가상으로 만든다."""

import json
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.schemas.free import FreeTeacher
from app.services import recommend
from app.services.recommend import FEATURES, rule_scores
from ml.recommend import MIN_RECORDS, Record, records, score, train
from tests.test_assistant import ask, s  # noqa: F401
from tests.test_conflicts import URL, change, slots  # noqa: F401


@pytest.fixture(autouse=True)
def forget():
    recommend.learned.cache_clear()
    yield
    recommend.learned.cache_clear()


def made(n: int, taste: list[float], noise: float = 0.3) -> list[Record]:
    """taste대로 고르는 가상 담당자의 기록"""
    r = np.random.default_rng(1)
    out = []
    for _ in range(n):
        size = 8
        x = np.column_stack(
            [
                r.random(size) < 0.3,
                r.integers(0, 6, size) / 7,
                r.random(size) < 0.4,
                r.random(size) < 0.4,
                r.integers(0, 10, size) / 10,
            ]
        ).astype(float)
        out.append(Record(x, int(np.argmax(x @ np.array(taste) + r.gumbel(0, noise, size)))))
    return out


def test_learns_what_the_person_prefers() -> None:
    """과목보다 그 반을 가르치는지, 보강을 적게 했는지를 보는 담당자"""
    data = made(200, [0.5, -0.5, 3, 0, -3])
    w, text = train(data)
    assert w is not None, text
    named = dict(zip(FEATURES, w, strict=True))
    assert named["그 반을 가르침"] > named["같은 과목"] > 0 > named["최근 보강 횟수"]
    test = made(300, [0.5, -0.5, 3, 0, -3])[200:]
    assert score(test, lambda x: x @ w)["1등"] > score(test, rule_scores)["1등"] + 0.2


def test_keeps_the_rule_when_not_better() -> None:
    assert train(made(MIN_RECORDS - 1, [0, 0, 3, 0, 0]))[0] is None
    assert train(made(200, [10, -1, 0, 0, 0], noise=0.0001))[0] is None


def test_records_go_back_to_the_moment_of_choice(
    client: TestClient,
    db: Session,
    s: SimpleNamespace,  # noqa: F811
) -> None:
    for period, who in ((1, s.free), (2, s.other)):
        body = change("substitute", period, group_id=s.g1.id, teacher_id=s.t1.id)
        res = client.post(URL, json=body | {"new_teacher_id": who.id})
        assert res.status_code == 201, res.text
    first, second = records(db)
    # 1교시: 이선생은 수업 중. 가여유·박여유 가운데 과목이 같은 박여유를 골랐다
    assert len(first.x) == 2 and first.x[first.chosen][0] == 1
    # 2교시: 앞서 1교시 보강을 맡은 박여유는 그날 시수·앞 교시·보강 횟수가 1씩 늘어 있다
    assert len(second.x) == 3
    [covered] = [row for row in second.x if row[4] > 0]
    assert tuple(covered) == pytest.approx((1, 1 / 7, 0, 1, 0.1))
    assert second.x[second.chosen][4] == 0


def test_draft_uses_learned_order(
    db: Session,
    s: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    text = "[내일|DATE] [1교시|PERIOD] [김선생|TEACHER] 선생님 [출장|REASON]"
    rule = [t.name for t in ask(db, "substitute", text).changes[0].candidates]
    assert rule == ["박여유", "가여유"]
    file = tmp_path / "substitute.json"
    file.write_text(json.dumps({"weights": dict.fromkeys(FEATURES, 0) | {"같은 과목": -1}}))
    monkeypatch.setattr(recommend, "FILE", file)
    recommend.learned.cache_clear()
    learned = [t.name for t in ask(db, "substitute", text).changes[0].candidates]
    assert learned == ["가여유", "박여유"]


def test_order_of_nobody() -> None:
    nobody: list[FreeTeacher] = []
    assert recommend.order(nobody, np.zeros((0, len(FEATURES)))) == []
