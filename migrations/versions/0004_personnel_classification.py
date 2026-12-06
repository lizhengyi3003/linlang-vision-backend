"""Add optional archive metadata without rewriting existing archive tables."""

from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    terms = op.create_table(
        "personnel_terms",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("name_key", sa.String(), nullable=False),
        sa.Column("parent_id", sa.String(), sa.ForeignKey("personnel_terms.id", ondelete="RESTRICT")),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.CheckConstraint("kind IN ('person_type', 'department', 'position', 'tag')", name="ck_personnel_kind"),
        sa.CheckConstraint("kind = 'department' OR parent_id IS NULL", name="ck_personnel_parent_kind"),
        sa.CheckConstraint("parent_id IS NULL OR parent_id <> id", name="ck_personnel_not_self_parent"),
    )
    op.create_index("uq_personnel_term_name", "personnel_terms",
                    ["kind", sa.text("coalesce(parent_id, '')"), "name_key"], unique=True)
    op.create_table(
        "personnel_profiles",
        sa.Column("subject_id", sa.String(), sa.ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("external_code", sa.String()),
        sa.Column("person_type_id", sa.String(), sa.ForeignKey("personnel_terms.id", ondelete="RESTRICT")),
        sa.Column("department_id", sa.String(), sa.ForeignKey("personnel_terms.id", ondelete="RESTRICT")),
        sa.Column("position_id", sa.String(), sa.ForeignKey("personnel_terms.id", ondelete="RESTRICT")),
    )
    op.create_table(
        "personnel_tags",
        sa.Column("subject_id", sa.String(), sa.ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tag_id", sa.String(), sa.ForeignKey("personnel_terms.id", ondelete="RESTRICT"), primary_key=True),
    )
    op.bulk_insert(terms, [
        {"id": "person_type_" + key, "kind": "person_type", "name": name, "name_key": name, "enabled": True}
        for key, name in (("internal", "编内"), ("external", "编外"), ("visitor", "临时来访"), ("other", "其他"))
    ])


def downgrade():
    # Only new classification data is discarded. Remove self-references before
    # SQLite's implicit DROP TABLE delete; legacy subject/image tables stay put.
    op.drop_table("personnel_tags")
    op.drop_table("personnel_profiles")
    op.drop_index("uq_personnel_term_name", table_name="personnel_terms")
    op.execute(sa.text("UPDATE personnel_terms SET parent_id = NULL"))
    op.drop_table("personnel_terms")
