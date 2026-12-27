"""Allow afterschool courses as groups (TCB-36)."""

import sqlalchemy as sa

from alembic import op

revision = "b7d2f4a61c93"
down_revision = "a6c9e8ad1120"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE grouptype ADD VALUE IF NOT EXISTS 'afterschool'")
    op.alter_column("groups", "grade", existing_type=sa.SmallInteger(), nullable=True)


def downgrade() -> None:
    # PostgreSQL은 enum 값을 지울 수 없어 'afterschool'은 남긴다.
    # 전 학년 강좌(grade 없음)가 있으면 NOT NULL에 걸려 멈춘다 → 강좌를 먼저 지울 것
    op.alter_column("groups", "grade", existing_type=sa.SmallInteger(), nullable=False)
