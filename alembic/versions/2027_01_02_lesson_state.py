"""Per-user bilingual practice progress."""
from alembic import op
import sqlalchemy as sa

revision = "lesson_state_01"
down_revision = "health_journal_01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "learning_lesson_state",
        sa.Column("user_id", sa.String(64), primary_key=True),
        sa.Column("lesson", sa.String(40), primary_key=True),
        sa.Column("completed", sa.Boolean(), nullable=False),
        sa.Column("saved", sa.Boolean(), nullable=False),
    )


def downgrade():
    op.drop_table("learning_lesson_state")
