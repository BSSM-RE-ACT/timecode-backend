import asyncio
import base64
from datetime import UTC, datetime, time, timedelta
from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.models.tables import ApiToken, ChangeLog, ImportBatch, Period, PeriodSet, Roster
from app.services.timetable_xlsx import HEADERS
from mcp_server import server, tokens


@pytest.fixture
def access(db, seed, monkeypatch):
    monkeypatch.setenv("MCP_SIGNING_KEY", "x" * 32)
    roster = Roster(name="관리자", email=seed.admin.email, kind="staff")
    periods = PeriodSet(term_id=seed.term.id, name="기본")
    db.add_all([roster, periods])
    db.flush()
    db.add(Period(period_set_id=periods.id, number=1, start_time=time(9), end_time=time(10)))
    seed.admin.roster_id = roster.id
    seed.admin.consented_at = datetime.now(UTC)
    seed.admin.google_subject = "123"
    db.commit()
    raw = tokens.issue(db, seed.admin.id)
    db.commit()
    monkeypatch.setenv("MCP_API_TOKEN", raw)
    monkeypatch.setattr(
        server,
        "SessionLocal",
        sessionmaker(
            bind=db.get_bind(), join_transaction_mode="create_savepoint", expire_on_commit=False
        ),
    )
    return dict(
        zip(
            HEADERS,
            ["2099-1", "2099-03-02", "월", 1, "T-1", "테스트수학", f"T{seed.t1.id}", ""],
            strict=True,
        )
    )


def test_import(access, db, seed):
    tools = asyncio.run(server.mcp.list_tools())
    assert len(tools) == 5
    assert seed.t1.name not in str(server.get_reference_data())
    exported = server.export_template([access])
    sheet = load_workbook(BytesIO(base64.b64decode(exported["base64"]))).active
    assert sheet["G2"].value == access["교사"]
    assert server.validate_rows([{**access, "교시": 8}])["violations"]
    result = server.validate_rows([access])
    assert not db.scalar(select(ImportBatch))
    db.commit()
    key = result["preview_id"]
    saved = server.upload_timetable(key)
    assert db.get(ImportBatch, saved["batch_id"]).source == "mcp"
    logs = db.scalars(select(ChangeLog).where(ChangeLog.batch_id == saved["batch_id"])).all()
    assert logs and all(log.source == "mcp" for log in logs)
    assert server.upload_timetable(key) == {"error": "validate_again"}


def test_stale(access, db, seed):
    key = server.validate_rows([access])["preview_id"]
    seed.t1.name = "변경"
    db.commit()
    assert server.upload_timetable(key) == {"error": "validate_again"}
    assert not db.scalar(select(ImportBatch))


def test_privacy(access):
    for key in [*HEADERS, "이메일"]:
        for tool in (server.validate_rows, server.export_template):
            assert tool([{**access, key: "a＠b.co"}]) == {"error": "invalid_or_private_data"}
    assert server.export_template([{**access, "교사": "김선생"}])["error"]


@pytest.mark.parametrize("field", ["scope", "revoked_at", "expires_at", "roles", "signature"])
def test_denied(field, access, db, seed, monkeypatch):
    record = db.scalar(select(ApiToken))
    now = datetime.now(UTC)
    assert timedelta(days=29) < record.expires_at - now <= timedelta(days=30)
    if field == "roles":
        seed.admin.roles = ["teacher"]
    elif field == "signature":
        monkeypatch.setenv("MCP_API_TOKEN", tokens.signed(record) + "a")
    else:
        setattr(record, field, {"scope": "read", "revoked_at": now, "expires_at": now}[field])
    db.commit()
    assert server.get_reference_data() == {"error": "unauthorized"}


def test_protocol(access):
    async def exercise():
        _, result = await server.mcp.call_tool("validate_rows", {"rows": [access]})
        assert result["preview_id"]
        _, denied = await server.mcp.call_tool("export_template", {"rows": [{"교사": "a@b.kr"}]})
        assert denied == {"error": "invalid_or_private_data"}

    asyncio.run(exercise())


def test_duplicate_names_keep_selected_teacher(access, db, seed):
    from app.models.tables import SlotTeacher

    seed.t2.name = seed.t1.name
    db.commit()
    key = server.validate_rows([access])["preview_id"]
    assert "batch_id" in server.upload_timetable(key)
    assert db.scalars(select(SlotTeacher.teacher_id)).all() == [seed.t1.id]


def test_preview_expires(access, monkeypatch):
    monkeypatch.setattr(server, "monotonic", lambda: 0)
    key = server.validate_rows([access])["preview_id"]
    monkeypatch.setattr(server, "monotonic", lambda: 900)
    assert server.upload_timetable(key) == {"error": "validate_again"}


def test_other_token_cannot_commit(access, db, seed, monkeypatch):
    key = server.validate_rows([access])["preview_id"]
    monkeypatch.setenv("MCP_API_TOKEN", tokens.issue(db, seed.admin.id))
    db.commit()
    assert server.upload_timetable(key) == {"error": "validate_again"}
    assert not db.scalar(select(ImportBatch))


def test_maintenance_blocks_validated_upload(access, db):
    from app.models.tables import SystemSetting

    key = server.validate_rows([access])["preview_id"]
    db.add(SystemSetting(key="maintenance", value={"enabled": True}))
    db.commit()
    assert server.upload_timetable(key) == {"error": "maintenance"}
    assert not db.scalar(select(ImportBatch))


def test_revoked_after_auth_cannot_commit(access, db, monkeypatch):
    key = server.validate_rows([access])["preview_id"]
    commit = server.commit_upload

    def revoke_before_commit(session, *args, **kwargs):
        record = db.get(ApiToken, kwargs["token_id"])
        record.revoked_at = datetime.now(UTC)
        db.commit()
        return commit(session, *args, **kwargs)

    monkeypatch.setattr(server, "commit_upload", revoke_before_commit)
    assert server.upload_timetable(key) == {"error": "unauthorized"}
    assert not db.scalar(select(ImportBatch))


def test_wrong_token_preserves_preview(access, db, seed, monkeypatch):
    key = server.validate_rows([access])["preview_id"]
    with monkeypatch.context() as patch:
        patch.setenv("MCP_API_TOKEN", tokens.issue(db, seed.admin.id))
        db.commit()
        assert server.upload_timetable(key) == {"error": "validate_again"}
    assert "batch_id" in server.upload_timetable(key)


def test_separate_token_validations_preserve_owner_preview(access, db, seed, monkeypatch):
    key = server.validate_rows([access])["preview_id"]
    with monkeypatch.context() as patch:
        patch.setenv("MCP_API_TOKEN", tokens.issue(db, seed.admin.id))
        db.commit()
        assert server.validate_rows([access])["preview_id"] != key
    assert "batch_id" in server.upload_timetable(key)


def test_latest_preview_replaces_only_own_previous(access):
    first = server.validate_rows([access])["preview_id"]
    second = server.validate_rows([access])["preview_id"]
    assert server.upload_timetable(first) == {"error": "validate_again"}
    assert "batch_id" in server.upload_timetable(second)


def test_afterschool_rows(access, db, seed):
    db.add_all(
        Period(
            period_set_id=db.scalar(select(PeriodSet.id)),
            number=n,
            start_time=time(n),
            end_time=time(n + 1),
        )
        for n in (8, 9)
    )
    db.commit()
    schema = server.get_template_schema()["afterschool"]
    values = ["2099-1", "2099-03-02", "2099-06-30", "로봇 제작", "전체", "월", "방과후1"]
    row = dict(zip(schema["columns"], [*values, access["교사"], ""], strict=True))
    result = server.validate_rows(courses=[row])
    assert result["violations"] == []
    assert server.upload_timetable(result["preview_id"])["row_counts"] == {"방과후": 1}
    late = server.validate_rows(courses=[{**row, "강좌명": "코딩", "시간": "방과후2"}])
    assert {(v["sheet"], v["cell"]) for v in late["violations"]} == {("방과후", "G2")}
    # 학생 명단 칸과 이메일은 받지 않는다
    refused = {"error": "invalid_or_private_data"}
    assert server.validate_rows(courses=[{**row, "학생": "홍길동"}]) == refused
    assert server.validate_rows(courses=[{**row, "강좌명": "a@b.kr"}]) == refused
