"""请求入站记录、业务顺序与事件发生时间。"""

from alembic import op

revision = "billing_003"
down_revision = "billing_002"


def upgrade() -> None:
    op.execute("""ALTER TABLE inbound
        ADD status SMALLINT NULL,
        ADD reason VARCHAR(128) NOT NULL DEFAULT '',
        ADD INDEX arrival(app,created)""")
    op.execute("""ALTER TABLE billing_ledgers
        ADD seq BIGINT NOT NULL AUTO_INCREMENT UNIQUE""")
    op.execute("""ALTER TABLE outbox_events
        ADD occurred TIMESTAMP(6) NULL,
        ADD delivered_at TIMESTAMP(6) NULL""")
