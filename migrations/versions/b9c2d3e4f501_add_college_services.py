"""Add college services, categories and requests.

Revision ID: b9c2d3e4f501
Revises: a8f1b7c2d901
"""
from alembic import op
import sqlalchemy as sa

revision = "b9c2d3e4f501"
down_revision = "a8f1b7c2d901"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "service_categories",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False, unique=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_table(
        "college_services",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("service_categories.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("price_som", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.CheckConstraint("price_som > 0", name="ck_service_price_positive"),
    )
    op.create_index("ix_college_services_category_id", "college_services", ["category_id"])
    op.create_table(
        "service_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("student_id", sa.Integer(), sa.ForeignKey("student_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("service_id", sa.Integer(), sa.ForeignKey("college_services.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("service_categories.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("service_name", sa.String(200), nullable=False),
        sa.Column("price_som", sa.Integer(), nullable=False),
        sa.Column("student_comment", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("admin_comment", sa.String(1000), nullable=True),
        sa.Column("reviewed_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("price_som > 0", name="ck_service_request_price_positive"),
        sa.CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="ck_service_request_status"),
    )
    for column in ("student_id", "category_id", "status"):
        op.create_index(f"ix_service_requests_{column}", "service_requests", [column])


def downgrade():
    op.drop_table("service_requests")
    op.drop_table("college_services")
    op.drop_table("service_categories")
