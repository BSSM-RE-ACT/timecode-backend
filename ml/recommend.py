"""보강 기록으로 '담당자가 누구를 고르는지'를 학습한다.

uv run python -m ml.recommend           # 기록이 있는 DB에 .env의 DATABASE_URL을 맞추고 실행
uv run python -m ml.recommend --dry-run # 점수만 보고 저장하지 않기

DB는 읽기만 한다. 저장하는 것은 기준별 가중치 숫자 5개뿐이고 이름이나 기록은 남지 않는다.
최근 기록 20%로 지금 규칙과 겨뤄서 더 잘 맞힐 때만 app/ai/weights/substitute.json을 쓴다.
"""

import argparse
import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import timedelta

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.models.tables import Change, ChangeScope, ChangeType, Subject, Teacher
from app.services.free import free_in
from app.services.recommend import FEATURES, FILE, RECENT_DAYS, features, rule_scores
from app.services.schedule import load_schedule

MIN_RECORDS = 50


@dataclass(frozen=True)
class Record:
    x: np.ndarray  # 그때 고를 수 있던 교사 × FEATURES
    chosen: int


def records(db: Session) -> Iterator[Record]:
    """저장된 보강마다 등록하던 때의 시간표로 돌아가 후보를 다시 구한다. 오래된 것부터."""
    everyone = list(db.scalars(select(Teacher).order_by(Teacher.name, Teacher.id)))
    subjects = {i: n for i, n in db.execute(select(Subject.id, Subject.name))}
    done = db.scalars(
        select(Change)
        .where(
            Change.type == ChangeType.substitute,
            Change.scope == ChangeScope.group,
            Change.period_number.is_not(None),
            Change.new_teacher_id.is_not(None),
        )
        .order_by(Change.id)
    ).all()
    schedules = {}
    for i, change in enumerate(done):
        day = change.date
        if day not in schedules:
            schedules[day] = load_schedule(db, day, day)
        now = schedules[day]
        s = replace(now, changes={day: [c for c in now.changes[day] if c.id < change.id]})
        cell = next(
            (
                c
                for c in s.cells(day)
                if (c.period_number, c.group_id) == (change.period_number, change.group_id)
            ),
            None,
        )
        found = free_in(s, everyone, day, change.period_number).periods
        if cell is None or not cell.has_lesson or not found:
            continue
        old = change.teacher_id or next(iter(cell.teacher_ids), None)
        candidates = [t for t in found[0].teachers if t.id != old]
        ids = [t.id for t in candidates]
        if len(ids) < 2 or change.new_teacher_id not in ids:
            continue
        since = day - timedelta(days=RECENT_DAYS)
        covers = Counter(c.new_teacher_id for c in done[:i] if since <= c.date <= day)
        subject = subjects.get(cell.subject_id or 0, "")
        yield Record(
            features(s, day, cell, subject, candidates, covers), ids.index(change.new_teacher_id)
        )


def fit(data: list[Record], steps: int = 2000, rate: float = 0.5, decay: float = 0.01):
    """고른 교사의 점수가 다른 후보보다 높아지게 (조건부 로지스틱 회귀)"""
    w = np.zeros(len(FEATURES))
    for _ in range(steps):
        grad = decay * w
        for r in data:
            p = np.exp((z := r.x @ w) - z.max())
            grad += (p / p.sum() @ r.x - r.x[r.chosen]) / len(data)
        w -= rate * grad
    return w


def score(data: list[Record], scores) -> dict[str, float]:
    """고른 교사가 몇 번째에 나오는지"""
    ranks = np.array(
        [
            1 + int(np.flatnonzero(np.argsort(-scores(r.x), kind="stable") == r.chosen)[0])
            for r in data
        ]
    )
    return {
        "1등": float((ranks == 1).mean()),
        "3등 안": float((ranks <= 3).mean()),
        "평균 역순위": float((1 / ranks).mean()),
    }


def train(data: list[Record]) -> tuple[np.ndarray | None, str]:
    """(가중치, 설명). 기록이 적거나 규칙보다 못하면 가중치는 None"""
    if len(data) < MIN_RECORDS:
        return None, f"보강 기록이 {len(data)}건이에요. {MIN_RECORDS}건부터 학습할 수 있어요."
    cut = len(data) * 4 // 5
    w = fit(data[:cut])
    before, after = score(data[cut:], rule_scores), score(data[cut:], lambda x: x @ w)
    lines = [f"기록 {len(data)}건 (학습 {cut}, 채점 {len(data) - cut})"]
    for name, result in (("지금 규칙", before), ("학습한 것", after)):
        lines.append(f"{name}: " + " · ".join(f"{k} {v:.2f}" for k, v in result.items()))
    if after["평균 역순위"] <= before["평균 역순위"]:
        return None, "\n".join([*lines, "규칙보다 낫지 않아서 규칙을 그대로 써요."])
    return w, "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    with SessionLocal() as db:
        w, text = train(list(records(db)))
    print(text)
    if w is None:
        return
    weights = {name: round(float(v), 4) for name, v in zip(FEATURES, w, strict=True)}
    print(" · ".join(f"{k} {v:+.2f}" for k, v in weights.items()))
    if not args.dry_run:
        FILE.write_text(json.dumps({"weights": weights}, ensure_ascii=False, indent=2) + "\n")
        print(f"{FILE} 저장. 커밋해야 서버에 반영돼요.")


if __name__ == "__main__":
    main()
