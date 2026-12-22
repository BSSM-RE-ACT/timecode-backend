"""개발용 샘플 시간표(app/sample_data.py, scripts/seed_dev.py) 검증."""

import datetime as dt
import importlib.util
from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.tables import BaseSlot, Change, ChangeLog, Term
from app.sample_data import (
    CLASSES,
    MAX_PERIOD,
    SAMPLE_WEEK,
    SUBJECTS,
    TERM_CODE,
    build,
    mask_teacher,
)
from app.services.conflict import list_issues
from app.services.overlay import CellStatus, resolve_day

_spec = importlib.util.spec_from_file_location(
    "seed_dev", Path(__file__).resolve().parent.parent / "scripts" / "seed_dev.py"
)
seed_dev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_dev)

WEEK = [SAMPLE_WEEK + dt.timedelta(days=i) for i in range(5)]


def test_every_class_has_full_week() -> None:
    d = build()
    hours = sum(h for h, _, _ in SUBJECTS.values())
    assert hours == 5 * MAX_PERIOD
    per_group = Counter(g for s in d.slots for g in s.group_ids)
    assert per_group == {d.group_id(c): hours for c in CLASSES}
    cells = {(s.group_ids, s.weekday, s.period_number) for s in d.slots}
    assert len(cells) == len(d.slots)


def test_build_is_deterministic() -> None:
    assert build().slots == build().slots


def test_no_double_booking_in_sample_week() -> None:
    d = build()
    for day in WEEK:
        seen: set[tuple[str, int, int]] = set()
        for cell in resolve_day(day, d.slots, d.changes):
            if cell.status not in (CellStatus.normal, CellStatus.changed):
                continue
            room = cell.room_id or d.groups[cell.group_id][2]
            for key in [("t", t, cell.period_number) for t in cell.teacher_ids] + [
                ("r", room, cell.period_number)
            ]:
                assert key not in seen, (day, key)
                seen.add(key)


def test_sample_changes_cover_each_type() -> None:
    d = build()
    assert {c.type.value for c in d.changes} == {"substitute", "swap", "room", "cancel", "event"}
    assert all(c.date in WEEK for c in d.changes)


def test_mask_teacher() -> None:
    assert mask_teacher("허윤진") == "허○진"
    assert mask_teacher("남궁민수") == "남○민수"


def test_export_mock_hides_names_and_memo() -> None:
    data = seed_dev.export_mock(build())
    assert all("○" in t["name"] for t in data["teachers"])
    g2 = data["timetables"]["groups"][str(data["sample_group_id"])]
    assert [day["date"] for day in g2][0] == SAMPLE_WEEK.isoformat()
    cells = [c for day in g2 for c in day["cells"]]
    assert all("memo" not in c for c in cells)
    assert any(c["changed"] for c in cells)
    assert len(g2) == 7


def test_ensure_local_blocks_shared_db() -> None:
    url = "postgresql+psycopg://u:p@{}:5432/timecode"
    seed_dev.ensure_local("local", url.format("localhost"))
    seed_dev.ensure_local("test", url.format("db"))
    with pytest.raises(SystemExit):
        seed_dev.ensure_local("local", url.format("192.0.2.10"))
    with pytest.raises(SystemExit):
        seed_dev.ensure_local("dev", url.format("localhost"))


def test_seed_into_db_without_conflicts(db: Session) -> None:
    if db.scalar(select(Term).where(Term.code == TERM_CODE)) is not None:
        pytest.skip("DB에 이미 샘플이 있음 (scripts/seed_dev.py --clear 후 다시)")
    d = seed_dev.seed(db)
    assert db.scalar(select(func.count()).select_from(BaseSlot)) == len(d.slots)
    assert db.scalar(select(func.count()).select_from(Change)) == len(d.changes)
    # 기본 시간표·변경은 모두 change_logs에 남는다
    assert db.scalar(select(func.count()).select_from(ChangeLog)) == len(d.slots) + len(d.changes)
    issues = list_issues(db, WEEK[0], WEEK[-1])
    assert [i for i in issues if i.severity == "error"] == []
