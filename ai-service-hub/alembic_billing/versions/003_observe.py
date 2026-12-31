"""请求入站记录、业务顺序与事件发生时间。"""

from alembic import op

revision = "billing_003"
down_revision = "billing_002"


def upgrade() -> None:
    # 入站记录补上 HTTP 状态和拒绝原因，诊断页按应用和时间查询。
    op.execute("""ALTER TABLE inbound
        ADD status SMALLINT NULL,
        ADD reason VARCHAR(128) NOT NULL DEFAULT '',
        ADD INDEX arrival(app,created)""")
    # 流水表增加全局自增 seq，列表按 seq 游标翻页不受新增行影响。
    op.execute("""ALTER TABLE billing_ledgers
        ADD seq BIGINT NOT NULL AUTO_INCREMENT UNIQUE""")
    # 事件发生时间和实际投递时间分开记录。
    op.execute("""ALTER TABLE outbox_events
        ADD occurred TIMESTAMP(6) NULL,
        ADD delivered_at TIMESTAMP(6) NULL""")
