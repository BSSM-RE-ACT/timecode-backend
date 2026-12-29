"""학급 담임

Revision ID: a8d4e6b1c270
Revises: f3a7c2d91b64
"""

import sqlalchemy as sa

from alembic import op

revision = "a8d4e6b1c270"
down_revision = "f3a7c2d91b64"
branch_labels = None
depends_on = None

FK = "fk_groups_homeroom_teacher_id_teachers"


def upgrade() -> None:
    op.add_column("groups", sa.Column("homeroom_teacher_id", sa.Integer(), nullable=True))
    op.create_foreign_key(op.f(FK), "groups", "teachers", ["homeroom_teacher_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint(op.f(FK), "groups", type_="foreignkey")
    op.drop_column("groups", "homeroom_teacher_id")
