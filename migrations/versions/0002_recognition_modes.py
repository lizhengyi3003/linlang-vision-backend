"""Persist recognition modes and cache reference-image features."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("subjects", "template_jobs", "alerts"):
        op.add_column(table, sa.Column("mode", sa.String(), server_default="face", nullable=False))
    op.create_table(
        "photo_features",
        sa.Column("photo_id", sa.String(), sa.ForeignKey("photos.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("pipeline", sa.String(), primary_key=True),
        sa.Column("vector", sa.JSON(), nullable=True),
        sa.Column("issue", sa.String(), nullable=True),
    )


def downgrade():
    op.drop_table("photo_features")
    for table in ("alerts", "template_jobs", "subjects"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("mode")
