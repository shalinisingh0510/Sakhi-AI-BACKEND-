"""Private health journal and revocable pregnancy sharing."""
from alembic import op
import sqlalchemy as sa

revision = "health_journal_01"
down_revision = "a1b2c3d4e5f6_rs"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "health_journal",
        sa.Column("profile_id", sa.String(36), sa.ForeignKey("health_profiles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("kind", sa.String(24), primary_key=True),
        sa.Column("day", sa.String(10), primary_key=True),
        sa.Column("value", sa.JSON, nullable=False),
    )
    op.create_table(
        "health_partner_access",
        sa.Column("owner", sa.String(36), sa.ForeignKey("health_profiles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("partner", sa.String(36), sa.ForeignKey("health_profiles.id", ondelete="CASCADE"), unique=True),
        sa.Column("digest", sa.String(64), unique=True),
        sa.Column("expires", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("health_partner_access")
    op.drop_table("health_journal")
