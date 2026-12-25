"""Run from the repo root: python -m scripts.migrate_legacy_auth (legacy TCB-2 DB only)."""

from alembic.config import Config
from sqlalchemy import create_engine, text

from alembic import command
from app.core.config import get_settings


def main() -> None:
    engine = create_engine(get_settings().database_url)
    with engine.begin() as db:
        db.exec_driver_sql("LOCK TABLE alembic_version, users, roster IN ACCESS EXCLUSIVE MODE")
        revisions = db.scalars(text("SELECT version_num FROM alembic_version")).all()
        if revisions != ["0001_auth_accounts"]:
            raise ValueError("0001_auth_accounts 전용 이전 명령입니다.")
        if db.scalar(text("SELECT 1 FROM users GROUP BY lower(email) HAVING count(*) > 1 LIMIT 1")):
            raise ValueError("같은 이메일에 연결된 계정이 여러 개입니다. 이전 전 확인하세요.")

        db.exec_driver_sql("CREATE SCHEMA tcb2_legacy")
        for table in ("alembic_version", "users", "roster"):
            db.exec_driver_sql(f"ALTER TABLE {table} SET SCHEMA tcb2_legacy")

        config = Config("alembic.ini")
        config.attributes["connection"] = db
        command.upgrade(config, "a6c9e8ad1120")
        db.exec_driver_sql("""
            INSERT INTO rosters (id, email, name, kind)
            SELECT id, lower(email), name, kind::rosterkind FROM tcb2_legacy.roster
        """)
        db.exec_driver_sql("""
            INSERT INTO users (id, email, name, google_subject, roles, roster_id, consented_at)
            SELECT id, lower(email), name, google_subject,
                   ARRAY(SELECT json_array_elements_text(roles)), roster_id, consented_at
            FROM tcb2_legacy.users
        """)
        for table in ("users", "rosters"):
            db.exec_driver_sql(f"""
                SELECT setval(pg_get_serial_sequence('{table}', 'id'),
                              COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM {table}
            """)
        db.exec_driver_sql(
            "DROP TABLE tcb2_legacy.users, tcb2_legacy.roster, tcb2_legacy.alembic_version"
        )
        db.exec_driver_sql("DROP SCHEMA tcb2_legacy")


if __name__ == "__main__":
    main()
