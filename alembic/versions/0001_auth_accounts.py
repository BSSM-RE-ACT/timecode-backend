"""Create the staff roster and Google-linked accounts."""

import sqlalchemy as sa

from alembic import op

revision = "0001_auth_accounts"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "roster",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.CheckConstraint("kind IN ('teacher', 'staff')", name="roster_kind"),
    )
    op.create_index("uq_roster_lower_email", "roster", [sa.text("lower(email)")], unique=True)
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("google_subject", sa.Text(), nullable=False, unique=True),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("roles", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("roster_id", sa.Integer(), sa.ForeignKey("roster.id", ondelete="SET NULL")),
        sa.Column("consented_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("users")
    op.drop_table("roster")
