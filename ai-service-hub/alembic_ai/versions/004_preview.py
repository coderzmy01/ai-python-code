"""每个试用版本记录明确的试用范围。"""

from alembic import op

revision = "ai_004"
down_revision = "ai_003"


def upgrade() -> None:
    # readers 为空表示不限名单；非空时只有名单里的成员能读到试用版。
    op.execute("ALTER TABLE documents ADD readers TEXT[]")
