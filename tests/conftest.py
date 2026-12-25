"""DB 테스트 공통. 실제 PostgreSQL을 쓰고 테스트마다 전부 롤백한다.

필요: docker compose up -d db && uv run alembic upgrade head
"""

import datetime as dt
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.deps import get_viewer
from app.core.config import get_settings
from app.core.db import engine, get_db
from app.core.security import CurrentUser, get_admin_user
from app.main import app
from app.models.tables import Group, GroupType, Room, Subject, Teacher, Term, User


@pytest.fixture
def db() -> Iterator[Session]:
    conn = engine.connect()
    outer = conn.begin()
    # 서비스의 commit/rollback은 SAVEPOINT에만 적용되고, 끝나면 바깥 트랜잭션째 롤백
    session = Session(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
    yield session
    session.close()
    outer.rollback()
    conn.close()


@pytest.fixture
def seed(db: Session) -> SimpleNamespace:
    s = SimpleNamespace(
        admin=User(email="admin@bssm.hs.kr", name="관리자", roles=["admin"]),
        teacher_user=User(email="t@bssm.hs.kr", name="교사", roles=["teacher"]),
        term=Term(code="2099-1", start_date=dt.date(2099, 3, 1), end_date=dt.date(2099, 7, 31)),
        math=Subject(name="테스트수학"),
        korean=Subject(name="테스트국어"),
        room=Room(name="테스트실"),
        g1=Group(code="T-1", type=GroupType.class_, grade=1, name="테스트 1반"),
        g2=Group(code="T-2", type=GroupType.class_, grade=1, name="테스트 2반"),
        t1=Teacher(name="김선생"),
        t2=Teacher(name="이선생"),
    )
    db.add_all(vars(s).values())
    db.commit()
    return s


def _login(user: User) -> None:
    current = CurrentUser(user.id, user.email, user.name, user.roles)
    app.dependency_overrides[get_admin_user] = lambda: current
    app.dependency_overrides[get_viewer] = lambda: current


@pytest.fixture
def anon(db: Session) -> Iterator[TestClient]:
    """로그인 안 한 클라이언트."""
    app.dependency_overrides[get_db] = lambda: db
    settings = get_settings()
    original = settings.admin_google_redirect_uri
    settings.admin_google_redirect_uri = "http://testserver/api/admin/auth/google/callback"
    try:
        yield TestClient(app)
    finally:
        settings.admin_google_redirect_uri = original
    app.dependency_overrides.clear()


@pytest.fixture
def client(anon: TestClient, seed: SimpleNamespace) -> TestClient:
    """admin으로 로그인한 클라이언트."""
    _login(seed.admin)
    return anon


@pytest.fixture
def teacher_client(anon: TestClient, seed: SimpleNamespace) -> TestClient:
    _login(seed.teacher_user)
    return anon
