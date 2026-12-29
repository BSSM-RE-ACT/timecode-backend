import datetime as dt
import json
import time
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import JSON, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_viewer
from app.api.routes import auth
from app.core import rate_limit
from app.core.db import get_db
from app.core.security import CurrentUser
from app.main import app
from app.models.base import Base
from app.models.tables import (
    AcademicEvent,
    BaseSlot,
    Change,
    ChangeScope,
    ChangeType,
    DaySchedule,
    EventKind,
    Group,
    GroupParent,
    GroupType,
    Holiday,
    Period,
    PeriodSet,
    Room,
    Roster,
    RosterKind,
    SlotGroup,
    SlotTeacher,
    Subject,
    Teacher,
    Term,
)

MONDAY = dt.date(2027, 3, 1)


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    # The read fixture only needs the scalar fields of PostgreSQL's ARRAY-backed table.
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE teachers (id INTEGER PRIMARY KEY, name TEXT, "
            "roster_id INTEGER, subjects TEXT, version INTEGER DEFAULT 1)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, google_subject TEXT UNIQUE, "
            "email TEXT, name TEXT, roles TEXT, consented_at TEXT, roster_id INTEGER)"
        )
        connection.exec_driver_sql(
            "INSERT INTO users VALUES (1, 'google-test-id', 'teacher@bssm.hs.kr', "
            "'교사', '[]', '2027-01-01', 1)"
        )
    monkeypatch.setattr(auth, "SessionLocal", sessionmaker(bind=engine))
    models = (
        AcademicEvent,
        BaseSlot,
        Change,
        DaySchedule,
        Group,
        GroupParent,
        Holiday,
        Period,
        PeriodSet,
        Room,
        Roster,
        SlotGroup,
        SlotTeacher,
        Subject,
        Term,
    )
    # SQLite에는 배열이 없다
    monkeypatch.setattr(Change.__table__.c.co_teacher_ids, "type", JSON())
    Base.metadata.create_all(engine, tables=[model.__table__ for model in models])
    with Session(engine) as db:
        db.add_all(
            [
                Term(id=1, code="2027-1", start_date=MONDAY, end_date=dt.date(2027, 7, 31)),
                PeriodSet(id=1, term_id=1, name="기본"),
                PeriodSet(id=2, term_id=1, name="단축"),
                Period(
                    id=1, period_set_id=1, number=1, start_time=dt.time(9), end_time=dt.time(10)
                ),
                Subject(id=1, name="수학"),
                Room(id=1, name="홈교실", is_special=False),
                Room(id=2, name="실습실", is_special=True),
                Group(id=1, code="1-1", type=GroupType.class_, name="1반", grade=1, home_room_id=1),
                Roster(id=1, email="teacher@bssm.hs.kr", name="교사", kind=RosterKind.teacher),
                Teacher(id=1, name="허수진"),
                Teacher(id=2, name="김하늘", roster_id=1),
                BaseSlot(
                    id=1,
                    term_id=1,
                    weekday=1,
                    period_number=1,
                    subject_id=1,
                    effective_from=MONDAY,
                ),
                SlotGroup(slot_id=1, group_id=1),
                SlotTeacher(slot_id=1, teacher_id=1),
                Change(
                    id=1,
                    date=MONDAY,
                    scope=ChangeScope.group,
                    group_id=1,
                    period_number=1,
                    type=ChangeType.substitute,
                    new_teacher_id=2,
                    room_id=2,
                    created_by=1,
                ),
                DaySchedule(date=MONDAY + dt.timedelta(days=7), period_set_id=2),
                Holiday(date=MONDAY + dt.timedelta(days=14), name="휴일"),
            ]
        )
        db.commit()

    def database():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = database
    monkeypatch.setattr(rate_limit.redis_client, "eval", lambda *_: (1, 60_000))
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db)
        engine.dispose()


def test_resolved_teacher_and_room_and_original_mask(reader: TestClient) -> None:
    for path in ("groups/1", "teachers/2", "rooms/2"):
        response = reader.get(f"/api/timetable/{path}", params={"date": MONDAY.isoformat()})
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-store"
        cell = response.json()["days"][0]["cells"][0]
        assert cell["teachers"][0]["name"] == "김○늘"
        assert cell["original"]["teachers"][0]["name"] == "허○진"
        assert cell["changed"] is True
    for path in ("teachers/1", "rooms/1"):
        result = reader.get(f"/api/timetable/{path}", params={"date": MONDAY.isoformat()})
        assert result.json()["days"][0]["cells"] == []


def test_week_navigation_and_limit(reader: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    url = "/api/timetable/groups/1"
    for offset in (7, 14, 21):
        monday = MONDAY + dt.timedelta(days=offset)
        response = reader.get(url, params={"week": monday.isoformat()})
        days = response.json()["days"]
        assert len(days) == 7
        assert days[0]["date"] == monday.isoformat()
        assert bool(days[0]["cells"]) == (offset == 21)
        assert days[0]["holiday"] == ("휴일" if offset == 14 else None)
    assert reader.get(url, params={"week": "2027-03-02"}).status_code == 422

    keys = []

    def consume(script, count, key, window):
        keys.append(key)
        return len(keys) * rate_limit.get_settings().rate_limit_ip_per_min, 30_001

    monkeypatch.setattr(rate_limit.redis_client, "eval", consume)
    assert reader.get(url).status_code == 200
    response = reader.get("/api/timetable/teachers/2")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "31"
    assert keys[0] == keys[1]


def test_login_state_controls_names(reader: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        auth.get_settings(), "jwt_secret", "test-signing-key-with-enough-characters"
    )
    identity = {"email": "teacher@bssm.hs.kr", "hd": "bssm.hs.kr", "subject": "google-test-id"}
    refresh_token = "test-refresh-session"
    access = auth.issue_access(auth.session_key("refresh", refresh_token), 1, int(time.time()) + 60)
    monkeypatch.setattr(
        auth.redis_client, "get", lambda key: json.dumps({"identity": identity, "user_id": 1})
    )
    assert reader.get("/api/timetable/me").status_code == 401
    reader.cookies.set(auth.ACCESS_COOKIE, access)
    reader.cookies.set(auth.REFRESH_COOKIE, refresh_token)
    url = "/api/timetable/groups/1"
    params = {"date": MONDAY.isoformat()}

    assert reader.get("/api/auth/me").status_code == 200
    cell = reader.get(url, params=params).json()["days"][0]["cells"][0]
    assert cell["teachers"][0]["name"] == "김하늘"
    assert cell["original"]["teachers"][0]["name"] == "허수진"

    my_schedule = reader.get("/api/timetable/me", params=params)
    assert my_schedule.status_code == 200
    assert my_schedule.headers["Cache-Control"] == "private, no-store"
    assert my_schedule.json()["days"][0]["cells"] == [cell]
    assert my_schedule.json()["homeroom"] is None

    # 담임이면 내 수업과 함께 볼 반을 알려 준다
    with auth.SessionLocal.begin() as db:
        db.get(Group, 1).homeroom_teacher_id = 2
    mine = reader.get("/api/timetable/me", params=params).json()
    assert mine["homeroom"] == {"id": 1, "name": "1반"}
    assert "homeroom" not in reader.get("/api/timetable/teachers/2", params=params).json()

    # A changed roster link must be revalidated before returning a personal timetable.
    with auth.SessionLocal.begin() as db:
        db.add(Roster(id=2, email="other@bssm.hs.kr", name="다른 교사", kind=RosterKind.teacher))
        db.flush()
        db.execute(text("UPDATE users SET roster_id = 2 WHERE id = 1"))
        db.get(Teacher, 1).roster_id = 2
    assert reader.get("/api/timetable/me", params=params).status_code == 403

    identity.pop("subject")
    assert reader.get("/api/auth/me").status_code == 401
    cell = reader.get(url, params=params).json()["days"][0]["cells"][0]
    assert cell["teachers"][0]["name"] == "김○늘"


def test_vacation_has_no_lessons(reader: TestClient) -> None:
    monday = MONDAY + dt.timedelta(days=21)
    params = {"date": monday.isoformat()}
    url = "/api/timetable/groups/1"
    assert reader.get(url, params=params).json()["days"][0]["cells"]

    db = next(app.dependency_overrides[get_db]())
    db.add(AcademicEvent(title="방학", kind=EventKind.vacation, start_date=monday, end_date=monday))
    db.commit()
    day = reader.get(url, params=params).json()["days"][0]
    assert day["cells"] == []
    assert day["holiday"] == "방학"


def test_admin_session_reveals_names(reader: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = auth.get_settings()
    monkeypatch.setattr(settings, "jwt_secret", "test-signing-key-with-enough-characters")
    monkeypatch.setattr(
        settings, "admin_google_redirect_uri", "http://testserver/api/admin/auth/google/callback"
    )
    identity = {"email": "teacher@bssm.hs.kr", "hd": "bssm.hs.kr", "subject": "google-test-id"}
    monkeypatch.setattr(
        auth.redis_client,
        "get",
        lambda key: json.dumps({"identity": identity, "user_id": 1, "aud": "admin"}),
    )
    account = auth.load_account(identity)
    monkeypatch.setattr(auth, "load_account", lambda _: {**account, "roles": ["admin"]})
    token = "test-refresh-session"
    session = auth.session_key("refresh", token, "admin")
    access = auth.issue_access(session, 1, int(time.time()) + 60, "admin")
    reader.cookies.set(auth.cookie_name(auth.ACCESS_COOKIE, "admin"), access)
    reader.cookies.set(auth.cookie_name(auth.REFRESH_COOKIE, "admin"), token)

    def name() -> str:
        params = {"date": MONDAY.isoformat()}
        days = reader.get("/api/timetable/groups/1", params=params).json()["days"]
        return days[0]["cells"][0]["teachers"][0]["name"]

    assert name() == "김하늘"
    # 관리자 쿠키는 관리자 호스트에서만 인정한다
    monkeypatch.setattr(
        settings, "admin_google_redirect_uri", "http://other/api/admin/auth/google/callback"
    )
    assert name() == "김○늘"


def test_target_lists(reader: TestClient) -> None:
    """시간표를 고르는 목록 (TCB-49): 비로그인은 교사 이름을 가린다."""
    response = reader.get("/api/groups")
    assert response.json() == [{"id": 1, "name": "1반", "code": "1-1", "type": "class", "grade": 1}]
    assert response.headers["Cache-Control"] == "private, no-store"
    assert reader.get("/api/rooms").json() == [
        {"id": 2, "name": "실습실", "is_special": True},
        {"id": 1, "name": "홈교실", "is_special": False},
    ]

    response = reader.get("/api/teachers")
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == [
        {"id": 2, "name": "김○늘", "subjects": []},
        {"id": 1, "name": "허○진", "subjects": []},
    ]
    app.dependency_overrides[get_viewer] = lambda: CurrentUser(1, "teacher@bssm.hs.kr", "교사", ())
    try:
        assert [t["name"] for t in reader.get("/api/teachers").json()] == ["김하늘", "허수진"]
    finally:
        app.dependency_overrides.pop(get_viewer)


def test_masked_teacher_order_does_not_hint_names(reader: TestClient) -> None:
    db = next(app.dependency_overrides[get_db]())
    db.execute(text("INSERT INTO teachers (id, name) VALUES (3, '김가늘')"))
    db.commit()
    assert [t["id"] for t in reader.get("/api/teachers").json()] == [2, 3, 1]


@pytest.mark.parametrize("path", ["groups", "teachers", "rooms", "periods?date=2027-03-01"])
def test_target_lists_limit_is_separate(
    reader: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    over = rate_limit.get_settings().rate_limit_ip_per_min + 1
    monkeypatch.setattr(
        rate_limit.redis_client,
        "eval",
        lambda script, count, key, window: (over if key.startswith("rate:targets:") else 1, 30_001),
    )
    assert reader.get(f"/api/{path}").status_code == 429
    assert reader.get("/api/timetable/groups/1").status_code == 200


def test_periods_follow_the_day(reader: TestClient) -> None:
    """교시 시각 (TCB-50): 날짜별 교시표가 있으면 그것을, 없으면 학기의 기본을 준다."""
    db = next(app.dependency_overrides[get_db]())
    db.add_all(
        [
            Period(id=2, period_set_id=2, number=1, start_time=dt.time(9), end_time=dt.time(9, 40)),
            Period(id=3, period_set_id=1, number=12, start_time=dt.time(17), end_time=dt.time(18)),
        ]
    )
    db.commit()

    def periods(day: dt.date) -> list[dict]:
        response = reader.get("/api/periods", params={"date": day.isoformat()})
        assert response.status_code == 200
        return response.json()

    # 방과후까지(1~11)만 준다
    assert periods(MONDAY) == [{"number": 1, "start_time": "09:00:00", "end_time": "10:00:00"}]
    short = periods(MONDAY + dt.timedelta(days=7))
    assert short == [{"number": 1, "start_time": "09:00:00", "end_time": "09:40:00"}]
    # 학기 밖
    assert periods(dt.date(2027, 8, 1)) == []
    assert reader.get("/api/periods").status_code == 422
