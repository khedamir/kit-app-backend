"""Account retention, token revocation and anonymous forum authors.

Revision ID: c0d3e4f5a612
Revises: b9c2d3e4f501
"""
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from alembic import op
import sqlalchemy as sa

revision = "c0d3e4f5a612"
down_revision = "b9c2d3e4f501"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    # Some installations added this model field manually; support either schema.
    columns = {column["name"] for column in sa.inspect(bind).get_columns("student_profiles")}
    if "student_workflow_id" not in columns:
        op.add_column("student_profiles", sa.Column("student_workflow_id", sa.Integer(), nullable=True))
        bind.execute(sa.text("""
            UPDATE student_profiles SET student_workflow_id = (
                SELECT MIN(student_workflow_id) FROM journal_processed_marks
                WHERE student_id = student_profiles.id
                HAVING COUNT(DISTINCT student_workflow_id) = 1
            )
        """))
    duplicate = bind.execute(sa.text("""
        SELECT student_workflow_id FROM student_profiles
        WHERE student_workflow_id IS NOT NULL
        GROUP BY student_workflow_id HAVING COUNT(*) > 1
    """)).first()
    if duplicate:
        raise RuntimeError("Duplicate journal identities exist. Resolve duplicate student profiles before applying this migration.")
    inspector = sa.inspect(bind)
    unique = inspector.get_unique_constraints("student_profiles") + inspector.get_indexes("student_profiles")
    if not any(item.get("column_names") == ["student_workflow_id"] and item.get("unique", True) for item in unique):
        op.create_index("uq_student_profiles_workflow", "student_profiles", ["student_workflow_id"], unique=True)

    op.add_column("users", sa.Column("token_version", sa.String(36), nullable=True))
    op.add_column("users", sa.Column("deleted_at", sa.DateTime(), nullable=True))
    op.add_column("users", sa.Column("deletion_expires_at", sa.DateTime(), nullable=True))
    rows = bind.execute(sa.text("SELECT id FROM users")).scalars().all()
    for user_id in rows:
        bind.execute(sa.text("UPDATE users SET token_version=:version WHERE id=:id"), {"version": str(uuid4()), "id": user_id})
    now = datetime.now(timezone.utc)
    local = now.astimezone(ZoneInfo("Europe/Moscow"))
    end = datetime(local.year, 7, 1, tzinfo=local.tzinfo) if local.month <= 6 else datetime(local.year + 1, 1, 1, tzinfo=local.tzinfo)
    bind.execute(sa.text("""UPDATE users SET deleted_at=:now, deletion_expires_at=:expiry
        WHERE role='student' AND is_active=false"""),
        {"now": now.replace(tzinfo=None), "expiry": end.astimezone(timezone.utc).replace(tzinfo=None)})
    with op.batch_alter_table("users") as batch:
        batch.alter_column("token_version", existing_type=sa.String(36), nullable=False)
    op.create_index("ix_users_deletion_expires_at", "users", ["deletion_expires_at"])

    for table in ("forum_topics", "forum_messages"):
        foreign_key = next(fk for fk in sa.inspect(bind).get_foreign_keys(table) if fk["constrained_columns"] == ["author_id"])
        name = foreign_key["name"] or f"fk_{table}_author_id_users"
        with op.batch_alter_table(table, naming_convention={"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}) as batch:
            batch.drop_constraint(name, type_="foreignkey")
            batch.alter_column("author_id", existing_type=sa.Integer(), nullable=True)
            batch.create_foreign_key(name, "users", ["author_id"], ["id"], ondelete="SET NULL")


def downgrade():
    raise RuntimeError("Account erasure cannot be reversed. Restore a pre-migration backup if rollback is required.")
