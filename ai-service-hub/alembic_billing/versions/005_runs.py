"""任务、分步调用和企业预算均落在原账务库。"""

from alembic import op

revision = "billing_005"
down_revision = "billing_004"


def upgrade() -> None:
    op.execute("""CREATE TABLE agent_runs(
        run_id CHAR(32) PRIMARY KEY,tenant VARCHAR(40) NOT NULL,
        app VARCHAR(48) NOT NULL,actor VARCHAR(40) NOT NULL,title VARCHAR(80) NOT NULL,
        budget INT NOT NULL,token_limit INT NOT NULL,call_limit INT NOT NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'running',reason VARCHAR(120) DEFAULT '',
        created TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
        finished TIMESTAMP(6) NULL, INDEX team_runs(tenant,created))""")
    op.execute("""ALTER TABLE billing_ledgers ADD run_id CHAR(32) NULL,
        ADD INDEX run_order(run_id,seq), ADD INDEX app_page(app,seq,cost)""")
    op.execute("""ALTER TABLE quota_accounts ADD month_limit BIGINT NULL,
        ADD service_floor INT NOT NULL DEFAULT 0""")
    op.execute("""ALTER TABLE api_keys ADD priority BOOLEAN NOT NULL DEFAULT FALSE""")
    op.execute("""UPDATE api_keys SET priority=TRUE
        WHERE app IN ('support','service','aftercare-a','aftercare-b') AND NOT live""")
