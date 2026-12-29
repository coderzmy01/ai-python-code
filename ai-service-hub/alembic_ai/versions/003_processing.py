"""向量批次检查点与会话顺序。"""

from alembic import op

revision = "ai_003"
down_revision = "ai_002"


def upgrade() -> None:
    op.execute("""ALTER TABLE document_versions
        ADD owner TEXT,
        ADD lease_until TIMESTAMPTZ""")
    op.execute("""CREATE TABLE vector_batches (
        version BIGINT REFERENCES document_versions(version),
        start_pos INT NOT NULL, vectors JSONB NOT NULL,
        PRIMARY KEY(version,start_pos))""")
    op.execute("""ALTER TABLE messages
        ADD business_seq BIGINT,
        ADD occurred TIMESTAMPTZ""")
    op.execute("""CREATE INDEX thread_order ON messages
        (tenant,app,actor,thread,business_seq DESC NULLS LAST)""")
