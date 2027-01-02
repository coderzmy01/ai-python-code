"""检索库保留多个不可变版本。单独移动发布指针。"""

from alembic import op

revision = "ai_001"
down_revision = None


# 文档、切片和审计都带有归属，检索先限制范围再排名。
def upgrade() -> None:
    # 向量扩展提供 vector 类型，切片同时存全文索引词和 32 维本地向量。
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    # documents 每个租户一行，active 和 preview 分别指向正式版与试用版。
    op.execute("""CREATE TABLE documents (
        tenant TEXT PRIMARY KEY, active BIGINT NOT NULL DEFAULT 0,
        preview BIGINT NOT NULL DEFAULT 0
    )""")
    # 版本不可变，正文和切片都按 version 关联。
    op.execute("""CREATE TABLE document_versions (
        version BIGSERIAL PRIMARY KEY, tenant TEXT NOT NULL, body TEXT NOT NULL,
        status TEXT NOT NULL, progress INT NOT NULL DEFAULT 0,
        fault BOOLEAN NOT NULL DEFAULT FALSE, error TEXT NOT NULL DEFAULT ''
    )""")
    # 切片带租户标签、全文词和向量，检索先按标签限定范围再排名。
    op.execute("""CREATE TABLE document_chunks (
        version BIGINT REFERENCES document_versions(version),
        pos INT, content TEXT NOT NULL, labels JSONB NOT NULL,
        words TSVECTOR NOT NULL, embedding VECTOR(32) NOT NULL,
        PRIMARY KEY(version,pos)
    )""")
    op.execute("CREATE INDEX chunks_fts ON document_chunks USING gin(words)")
    op.execute("CREATE INDEX chunks_labels ON document_chunks USING gin(labels)")
    # 审计、会话和死信表；会话按企业、应用、线程加索引方便读历史。
    op.execute("""CREATE TABLE audit_logs (
        event_id TEXT PRIMARY KEY, tenant TEXT, app TEXT, rid TEXT, detail JSONB
    )""")
    op.execute("""CREATE TABLE messages (
        rid TEXT PRIMARY KEY, tenant TEXT, app TEXT, thread TEXT,
        question TEXT, answer TEXT, created TIMESTAMPTZ DEFAULT now()
    )""")
    op.execute("""CREATE INDEX history ON messages(tenant,app,thread,created)""")
    op.execute("""CREATE TABLE dead_letter_tasks (
        version BIGINT PRIMARY KEY, reason TEXT, created TIMESTAMPTZ DEFAULT now()
    )""")
