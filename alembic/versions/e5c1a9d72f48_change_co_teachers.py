"""교체한 수업을 여럿이 가르칠 때 나머지 교사

Revision ID: e5c1a9d72f48
Revises: d4a83c0e6b19
"""

import sqlalchemy as sa

from alembic import op

revision = "e5c1a9d72f48"
down_revision = "d4a83c0e6b19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "changes",
        sa.Column("co_teacher_ids", sa.ARRAY(sa.Integer()), server_default="{}", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("changes", "co_teacher_ids")
