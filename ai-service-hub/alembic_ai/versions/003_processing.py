"""向量批次检查点与会话顺序。"""

from alembic import op

revision = "ai_003"
down_revision = "ai_002"


def upgrade() -> None:
    # 任务租约：owner 是当前处理者，lease_until 到期后其他 Worker 才能接管。
    op.execute("""ALTER TABLE document_versions
        ADD owner TEXT,
        ADD lease_until TIMESTAMPTZ""")
    # 每 8 片的向量检查点，失败重跑只补还没保存的批次。
    op.execute("""CREATE TABLE vector_batches (
        version BIGINT REFERENCES document_versions(version),
        start_pos INT NOT NULL, vectors JSONB NOT NULL,
        PRIMARY KEY(version,start_pos))""")
    # 会话记录业务顺序和业务发生时间，读取排序不受写库延迟影响。
    op.execute("""ALTER TABLE messages
        ADD business_seq BIGINT,
        ADD occurred TIMESTAMPTZ""")
    op.execute("""CREATE INDEX thread_order ON messages
        (tenant,app,actor,thread,business_seq DESC NULLS LAST)""")
