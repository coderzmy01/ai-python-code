"""仅扩充仍使用出厂设置的本地演示身份。"""

from alembic import op

revision = "billing_004"
down_revision = "billing_003"


def upgrade() -> None:
    op.execute("""UPDATE api_keys SET libraries='handbook,manual'
      WHERE app IN ('trainer','trainer2','support','service') AND live=0
      AND digest=SHA2(CONCAT('demo-',app),256) AND libraries='manual'
      AND enabled AND can_read AND NOT require_member""")
