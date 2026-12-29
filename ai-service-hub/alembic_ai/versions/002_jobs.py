"""用文档版本本身做待派发任务。先落库，再向队列发送通知。"""

from alembic import op

revision = "ai_002"
down_revision = "ai_001"


def upgrade() -> None:
    op.execute("""ALTER TABLE document_versions
        ADD COLUMN retry_at TIMESTAMPTZ DEFAULT now(),
        ADD COLUMN deliveries INT NOT NULL DEFAULT 0,
        ADD COLUMN encoder TEXT NOT NULL DEFAULT 'local'""")
    op.execute("""CREATE INDEX delivery ON document_versions(retry_at)
        WHERE status='building'""")
    op.execute("ALTER TABLE document_chunks ADD COLUMN semantic VECTOR")
    op.execute("ALTER TABLE messages ADD COLUMN actor TEXT NOT NULL DEFAULT ''")
    op.execute("CREATE TABLE platform_mode(id INT PRIMARY KEY,mode TEXT NOT NULL)")
    op.execute("""INSERT INTO platform_mode SELECT 1,'mock'
        WHERE EXISTS (SELECT 1 FROM documents)""")
