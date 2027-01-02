"""可恢复的在途操作、独立入站记录和配置历史。"""

from alembic import op

revision = "billing_002"
down_revision = "billing_001"


def upgrade() -> None:
    # 旧版本的 processing 记录没有上游发送证据，恢复时只能待查。
    # dispatch 记是否已发给上游，deadline 是处理截止时间，索引支持恢复扫描和企业分页。
    op.execute("""ALTER TABLE billing_ledgers
        ADD dispatch VARCHAR(16) NOT NULL DEFAULT 'unknown',
        ADD deadline DATETIME NULL,
        ADD INDEX rescue(state,deadline),
        ADD INDEX team_time(tenant,created,rid)""")
    # 应用策略扩展：启用、过期时间、预算、可调模型、可读库、强制成员凭据和运行模式。
    op.execute("""ALTER TABLE api_keys ADD enabled BOOLEAN NOT NULL DEFAULT TRUE,
        ADD expires DATETIME NULL, ADD budget BIGINT NULL,
        ADD routes VARCHAR(500) NOT NULL DEFAULT 'smart-chat',
        ADD libraries VARCHAR(500) NOT NULL DEFAULT 'manual',
        ADD require_member BOOLEAN NOT NULL DEFAULT FALSE,
        ADD live BOOLEAN NOT NULL DEFAULT FALSE""")
    # 成员表：管理员、主管、员工三类角色，密钥同样只存摘要。
    op.execute("""CREATE TABLE members(
        id CHAR(16) PRIMARY KEY,tenant VARCHAR(40) NOT NULL,title VARCHAR(64) NOT NULL,
        role VARCHAR(16) NOT NULL,digest CHAR(64) UNIQUE NOT NULL,
        libraries VARCHAR(500) NOT NULL,enabled BOOLEAN NOT NULL DEFAULT TRUE,
        INDEX member_list(tenant))""")
    # 入站记录每次 HTTP 请求：request_id 是入站编号，rid 是业务编号。
    op.execute("""CREATE TABLE inbound(
        request_id CHAR(32) PRIMARY KEY,rid CHAR(32) NOT NULL,
        app VARCHAR(48) NOT NULL,actor VARCHAR(40) NOT NULL,
        outcome VARCHAR(24) NOT NULL,created TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
        INDEX operation(rid,created))""")
    # 路由配置按版本追加，历史版本保留，方便回放已经开始的操作。
    op.execute("""CREATE TABLE route_versions(
        version BIGINT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(64) NOT NULL,
        config JSON NOT NULL, created TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX current_route(name,version))""")
    # 人工核对的调整记录。
    op.execute("""CREATE TABLE adjustments(
        rid CHAR(32) PRIMARY KEY, note VARCHAR(250) NOT NULL,
        amount INT NOT NULL, operator_id VARCHAR(40) NOT NULL,
        created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
    # 平台模式标记，与 PostgreSQL 侧一致才允许启动。
    op.execute("""CREATE TABLE platform_mode(
        id INT PRIMARY KEY, mode VARCHAR(8) NOT NULL)""")
    op.execute("""INSERT INTO platform_mode SELECT 1,'mock'
        WHERE EXISTS (SELECT 1 FROM quota_accounts)""")
