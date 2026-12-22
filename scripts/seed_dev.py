"""개발용 샘플 시간표를 DB에 넣는다 (데이터 내용은 app/sample_data.py).

    docker compose up -d db && uv run alembic upgrade head
    uv run python scripts/seed_dev.py            # 빈 DB에 넣기
    uv run python scripts/seed_dev.py --reset    # 모든 테이블 비우고 다시 넣기 (로컬 DB만)
    uv run python scripts/seed_dev.py --clear    # 비우기만 (pytest는 빈 DB를 가정하니 테스트 전에)
    uv run python scripts/seed_dev.py --export-mock \
        ../timecode-frontend/packages/api/mocks/data/sample-timetable.json

--export-mock은 DB 없이 프론트 MSW 목 JSON만 만든다 (시간표 조회 API 응답 형태, 교사 이름 마스킹).
"""

import argparse
import datetime as dt
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import make_url, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.models.base import Base  # noqa: E402
from app.models.tables import (  # noqa: E402
    Group,
    GroupType,
    Period,
    PeriodSet,
    Room,
    Subject,
    Teacher,
    Term,
    User,
)
from app.sample_data import (  # noqa: E402
    MAX_PERIOD,
    PERIOD_TIMES,
    SAMPLE_GROUP_CODE,
    SAMPLE_TODAY,
    SAMPLE_WEEK,
    SEED_USER,
    TERM_CODE,
    TERM_END,
    TERM_START,
    SampleData,
    build,
    mask_teacher,
)
from app.schemas.base_slot import BaseSlotCreate  # noqa: E402
from app.schemas.change import ChangeCreate  # noqa: E402
from app.services import base_slot as slot_service  # noqa: E402
from app.services import change as change_service  # noqa: E402
from app.services.overlay import CellStatus, base_cells, resolve_day  # noqa: E402

# ---------- DB ----------
LOCAL_DB_HOSTS = {"localhost", "127.0.0.1", "::1", "db"}  # db = docker compose 서비스 이름


def ensure_local(env: str, database_url: str) -> None:
    """실제 시간표가 든 공용 개발 DB를 비우지 않도록 내 컴퓨터의 DB에서만 허용한다."""
    if env not in ("local", "test"):
        raise SystemExit("샘플 데이터는 ENV=local/test 에서만 넣을 수 있습니다.")
    host = make_url(database_url).host
    if host not in LOCAL_DB_HOSTS:
        raise SystemExit(f"샘플 데이터는 로컬 DB에만 넣을 수 있습니다. (지금 DB: {host})")


def reset(db: Session) -> None:
    tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    db.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    db.commit()


def seed(db: Session, d: SampleData | None = None) -> SampleData:
    """빈 DB 기준. 기본 시간표·변경은 서비스를 거쳐 넣어 change_logs도 남는다."""
    d = d or build()
    if db.scalar(select(Term).where(Term.code == TERM_CODE)) is not None:
        raise SystemExit(f"이미 {TERM_CODE} 학기가 있습니다. --reset 으로 비우고 다시 넣으세요.")

    user = User(email=SEED_USER[0], name=SEED_USER[1], roles=["admin"])
    term = Term(code=TERM_CODE, start_date=TERM_START, end_date=TERM_END)
    db.add_all([user, term])
    db.flush()
    period_set = PeriodSet(term_id=term.id, name="기본")
    db.add(period_set)
    db.flush()
    db.add_all(
        Period(period_set_id=period_set.id, number=i, start_time=a, end_time=b)
        for i, (a, b) in enumerate(PERIOD_TIMES, 1)
    )

    # 빈 DB(--reset)면 id가 sample_data·목 JSON과 같아진다. 아니어도 아래에서 id를 바꿔 넣는다
    subjects = {k: Subject(name=v) for k, v in d.subjects.items()}
    rooms = {k: Room(name=n, is_special=sp) for k, (n, sp) in d.rooms.items()}
    teachers = {
        k: Teacher(name=v, subjects=d.teacher_subjects[k] or None) for k, v in d.teachers.items()
    }
    for objs in (subjects, rooms, teachers):
        for obj in objs.values():
            db.add(obj)
            db.flush()
    groups = {}
    for k, (code, name, room) in d.groups.items():
        groups[k] = Group(
            code=code,
            type=GroupType.class_,
            grade=int(code.split("-")[0]),
            name=name,
            home_room_id=rooms[room].id,
        )
        db.add(groups[k])
        db.flush()
    db.commit()
    sid = {k: o.id for k, o in subjects.items()}
    rid = {k: o.id for k, o in rooms.items()}
    tid = {k: o.id for k, o in teachers.items()}
    gid = {k: o.id for k, o in groups.items()}

    def opt(ids: dict[int, int], key: int | None) -> int | None:
        return None if key is None else ids[key]

    for s in d.slots:
        slot_service.create_slot(
            db,
            BaseSlotCreate(
                term_id=term.id,
                weekday=s.weekday,
                period_number=s.period_number,
                subject_id=sid[s.subject_id],
                room_id=opt(rid, s.room_id),
                effective_from=s.effective_from,
                effective_to=s.effective_to,
                group_ids=[gid[g] for g in s.group_ids],
                teacher_ids=[tid[t] for t in s.teacher_ids],
            ),
            user.id,
        )

    # 교체 짝은 한 번에 등록해야 검증을 통과한다
    pairs: dict[int, uuid.UUID] = {}
    batches: list[list[ChangeCreate]] = []
    for c in d.changes:
        item = ChangeCreate(
            date=c.date,
            period_number=c.period_number,
            scope=c.scope,
            group_id=opt(gid, c.group_id),
            teacher_id=opt(tid, c.teacher_id),
            type=c.type,
            subject_id=opt(sid, c.subject_id),
            new_teacher_id=opt(tid, c.new_teacher_id),
            room_id=opt(rid, c.room_id),
            swap_pair_id=pairs.setdefault(c.pair, uuid.uuid4()) if c.pair else None,
            memo=c.memo,
        )
        if c.pair and batches and batches[-1][0].swap_pair_id == item.swap_pair_id:
            batches[-1].append(item)
        else:
            batches.append([item])
    for items in batches:
        change_service.create_changes(db, items, user.id)
    return d


# ---------- 프론트 목 JSON ----------
def _week_days() -> list[dt.date]:
    return [SAMPLE_WEEK + dt.timedelta(days=i) for i in range(7)]


def export_mock(d: SampleData) -> dict[str, object]:
    """시간표 조회 API(TCB-9 /timetable/{groups|teachers|rooms}/{id}) 응답과 같은 모양.

    비로그인 응답처럼 교사 이름은 가리고 memo는 넣지 않는다. 휴강 칸은 조회 API처럼 빠진다.
    """
    teachers = {k: mask_teacher(v) for k, v in d.teachers.items()}
    room_names = {k: v[0] for k, v in d.rooms.items()}
    home = {k: v[2] for k, v in d.groups.items()}

    def named(table: dict[int, str], key: int | None) -> dict[str, object] | None:
        return {"id": key, "name": table[key]} if key in table else None

    def lesson(cell) -> dict[str, object]:  # noqa: ANN001
        room = cell.room_id if cell.room_id is not None else home[cell.group_id]
        return {
            "subject": named(d.subjects, cell.subject_id),
            "teachers": [named(teachers, t) for t in cell.teacher_ids],
            "room": named(room_names, room),
        }

    targets: dict[str, dict[int, list[dict[str, object]]]] = {
        "groups": {k: [] for k in d.groups},
        "teachers": {k: [] for k in d.teachers},
        "rooms": {k: [] for k in d.rooms},
    }
    group_names = {k: v[1] for k, v in d.groups.items()}
    for day in _week_days():
        cells = resolve_day(day, d.slots, d.changes)
        base = base_cells(d.slots, day)
        per: dict[str, dict[int, list[dict[str, object]]]] = {
            t: {k: [] for k in ids} for t, ids in targets.items()
        }
        for cell in cells:
            if cell.status == CellStatus.cancelled or not 1 <= cell.period_number <= MAX_PERIOD:
                continue
            values = lesson(cell)
            prev = base.get((cell.period_number, cell.group_id))
            row = {
                **values,
                "period_number": cell.period_number,
                "group": named(group_names, cell.group_id),
                "status": cell.status.value,
                "changed": bool(cell.change_ids),
                "original": lesson(prev) if prev and cell.change_ids else None,
            }
            per["groups"][cell.group_id].append(row)
            for t in cell.teacher_ids:
                per["teachers"][t].append(row)
            if values["room"]:
                per["rooms"][values["room"]["id"]].append(row)  # type: ignore[index]
        for t, by_id in per.items():
            for k, rows in by_id.items():
                targets[t][k].append({"date": day.isoformat(), "cells": rows})

    return {
        "_comment": "scripts/seed_dev.py --export-mock 로 만든 가상 샘플. 직접 고치지 말 것.",
        "sample_week": SAMPLE_WEEK.isoformat(),
        "sample_today": SAMPLE_TODAY.isoformat(),
        "sample_group_id": d.group_id(SAMPLE_GROUP_CODE),
        "term": {
            "id": 1,
            "code": TERM_CODE,
            "start_date": TERM_START.isoformat(),
            "end_date": TERM_END.isoformat(),
        },
        "periods": [
            {"number": i, "start_time": a.strftime("%H:%M"), "end_time": b.strftime("%H:%M")}
            for i, (a, b) in enumerate(PERIOD_TIMES, 1)
        ],
        "groups": [
            {"id": k, "code": c, "type": "class", "grade": int(c[0]), "name": n}
            for k, (c, n, _) in d.groups.items()
        ],
        "teachers": [
            {"id": k, "name": teachers[k], "subjects": d.teacher_subjects[k]} for k in d.teachers
        ],
        "rooms": [{"id": k, "name": n, "is_special": sp} for k, (n, sp) in d.rooms.items()],
        "subjects": [{"id": k, "name": v} for k, v in d.subjects.items()],
        "timetables": {
            t: {str(k): days for k, days in by_id.items()} for t, by_id in targets.items()
        },
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--reset", action="store_true", help="모든 테이블을 비우고 넣는다")
    p.add_argument("--clear", action="store_true", help="모든 테이블을 비우기만 한다")
    p.add_argument("--export-mock", type=Path, help="DB 대신 프론트 목 JSON을 이 경로에 쓴다")
    args = p.parse_args()

    if args.export_mock:
        data = export_mock(build())
        args.export_mock.parent.mkdir(parents=True, exist_ok=True)
        args.export_mock.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n")
        print(f"wrote {args.export_mock}")
        return

    settings = get_settings()
    ensure_local(settings.env, settings.database_url)
    from app.core.db import SessionLocal

    with SessionLocal() as db:
        if args.reset or args.clear:
            reset(db)
        if args.clear:
            print("모든 테이블을 비웠습니다.")
            return
        d = seed(db)
    print(f"샘플 시간표: 반 {len(d.groups)}개, 기본 칸 {len(d.slots)}개, 변경 {len(d.changes)}건")
    print(f"샘플 주 {SAMPLE_WEEK} (오늘 {SAMPLE_TODAY}, 기준 {SAMPLE_GROUP_CODE})")


if __name__ == "__main__":
    main()
