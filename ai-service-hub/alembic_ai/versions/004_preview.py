"""每个试用版本记录明确的试用范围。"""

from alembic import op

revision = "ai_004"
down_revision = "ai_003"


def upgrade() -> None:
    op.execute("ALTER TABLE documents ADD readers TEXT[]")
