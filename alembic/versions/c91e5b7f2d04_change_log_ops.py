"""Group change logs by operation so they can be undone."""

import sqlalchemy as sa

from alembic import op

revision = "c91e5b7f2d04"
down_revision = "b7d2f4a61c93"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # undo_stacks는 지금까지 아무 데서도 쓰지 않아 비어 있다
    op.drop_column("undo_stacks", "batch_id")
    op.add_column(
        "undo_stacks", sa.Column("stacked", sa.Boolean(), server_default="true", nullable=False)
    )
    op.add_column(
        "undo_stacks",
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.add_column("change_logs", sa.Column("op_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_change_logs_op_id_undo_stacks", "change_logs", "undo_stacks", ["op_id"], ["id"]
    )
    op.create_index("ix_change_logs_op_id", "change_logs", ["op_id"])
    op.create_index("ix_change_logs_entity_entity_id", "change_logs", ["entity", "entity_id"])


def downgrade() -> None:
    op.drop_index("ix_change_logs_entity_entity_id", "change_logs")
    op.drop_index("ix_change_logs_op_id", "change_logs")
    op.drop_constraint("fk_change_logs_op_id_undo_stacks", "change_logs", type_="foreignkey")
    op.drop_column("change_logs", "op_id")
    # 되돌리면 이 표는 다시 쓰이지 않는다. batch_id는 NOT NULL이라 남은 줄을 비운다
    op.execute("DELETE FROM undo_stacks")
    op.drop_column("undo_stacks", "created_at")
    op.drop_column("undo_stacks", "stacked")
    op.add_column("undo_stacks", sa.Column("batch_id", sa.Integer(), nullable=False))
