"""보강 후보 순서.

기본은 같은 과목 먼저, 그날 시수 적은 순. 보강 기록으로 학습한 가중치(ml/recommend.py)가 있으면
담당자가 평소 고르던 기준대로 점수를 매긴다. 순서만 정하고 고르는 것은 사람이 한다.
"""

import datetime as dt
import json
from collections import Counter
from collections.abc import Iterable
from functools import cache

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ai.model import WEIGHTS
from app.ai.values import key
from app.models.tables import Change, ChangeType
from app.schemas.free import FreeTeacher
from app.services.overlay import Cell
from app.services.schedule import Schedule

FILE = WEIGHTS / "substitute.json"
RECENT_DAYS = 60
# 순서를 바꾸거나 더하면 다시 학습해야 한다
FEATURES = ("같은 과목", "그날 시수", "그 반을 가르침", "앞뒤 교시에 수업", "최근 보강 횟수")


def recent_covers(db: Session, day: dt.date) -> Counter[int]:
    """최근 두 달 동안 교사별 보강 횟수"""
    since = day - dt.timedelta(days=RECENT_DAYS)
    rows = db.execute(
        select(Change.new_teacher_id, func.count())
        .where(
            Change.type == ChangeType.substitute,
            Change.new_teacher_id.is_not(None),
            Change.date.between(since, day),
        )
        .group_by(Change.new_teacher_id)
    )
    return Counter({teacher: n for teacher, n in rows})


def features(
    s: Schedule,
    day: dt.date,
    lesson: Cell,
    subject: str,
    candidates: Iterable[FreeTeacher],
    covers: Counter[int],
) -> np.ndarray:
    """후보 수 × FEATURES. 누구인지는 넣지 않아서 이름을 외울 수 없다."""
    near = {
        t
        for c in s.cells(day)
        if c.has_lesson and abs(c.period_number - lesson.period_number) == 1
        for t in c.teacher_ids
    }
    knows = {
        t
        for slot in s.slots.get(day, ())
        if lesson.group_id in slot.group_ids
        for t in slot.teacher_ids
    }
    rows = [
        (
            key(subject) in map(key, t.subjects),
            t.day_hours / 7,
            t.id in knows,
            t.id in near,
            min(covers[t.id], 10) / 10,
        )
        for t in candidates
    ]
    return np.array(rows, dtype=float).reshape(-1, len(FEATURES))


def rule_scores(x: np.ndarray) -> np.ndarray:
    """학습 전 기준: 같은 과목 먼저, 그날 시수 적은 순"""
    return 10 * x[:, 0] - x[:, 1]


@cache
def learned() -> np.ndarray | None:
    if not FILE.exists():
        return None
    saved = json.loads(FILE.read_text())["weights"]
    return np.array([saved[name] for name in FEATURES])


def order(candidates: list[FreeTeacher], x: np.ndarray) -> list[FreeTeacher]:
    """점수 높은 순. 점수가 같으면 받은 순서(시수, 이름) 그대로"""
    if not candidates:
        return []
    weights = learned()
    scores = rule_scores(x) if weights is None else x @ weights
    return [candidates[i] for i in np.argsort(-scores, kind="stable")]
