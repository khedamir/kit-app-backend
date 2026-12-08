"""Email verification codes and shared rate limits."""
from alembic import op
import sqlalchemy as sa

revision = "c2e4f6a8b013"
down_revision = "c0d3e4f5a612"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("email_verified_at", sa.DateTime(), nullable=True))
    op.create_table("email_verifications",
        sa.Column("email_key", sa.String(64), primary_key=True),
        sa.Column("student_workflow_id", sa.Integer(), nullable=False),
        sa.Column("nonce", sa.String(32), nullable=False),
        sa.Column("code_digest", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False))
    op.create_index("ix_email_verifications_expires_at", "email_verifications", ["expires_at"])
    op.create_table("email_rate_limits",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("window_start", sa.DateTime(), nullable=False),
        sa.Column("last_sent_at", sa.DateTime(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False))
    op.create_index("ix_email_rate_limits_window_start", "email_rate_limits", ["window_start"])


def downgrade():
    op.drop_table("email_rate_limits")
    op.drop_table("email_verifications")
    op.drop_column("users", "email_verified_at")
