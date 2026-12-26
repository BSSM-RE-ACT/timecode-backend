"""기준 데이터 낙관적 잠금용 version

Revision ID: d4a83c0e6b19
Revises: c91e5b7f2d04
"""

import sqlalchemy as sa

from alembic import op

revision = "d4a83c0e6b19"
down_revision = "c91e5b7f2d04"
branch_labels = None
depends_on = None

TABLES = (
    "rosters",
    "teachers",
    "terms",
    "period_sets",
    "day_schedules",
    "holidays",
    "subjects",
    "rooms",
    "groups",
)


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("version", sa.Integer(), server_default="1", nullable=False))


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_column(table, "version")
