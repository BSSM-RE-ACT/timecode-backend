"""사용자 피드백

Revision ID: f3a7c2d91b64
Revises: e5c1a9d72f48
"""

import sqlalchemy as sa

from alembic import op

revision = "f3a7c2d91b64"
down_revision = "e5c1a9d72f48"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "feedbacks",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Enum("bug", "idea", "etc", name="feedbackkind"), nullable=False),
        sa.Column("page", sa.String(), nullable=False),
        sa.Column("situation", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("expected", sa.Text(), nullable=True),
        sa.Column("done", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_feedbacks")),
    )


def downgrade() -> None:
    op.drop_table("feedbacks")
    sa.Enum(name="feedbackkind").drop(op.get_bind())
