"""存量企业、应用凭据、计费与待投递事件。"""

from alembic import op

revision = "billing_001"
down_revision = None


# 所有点数均为整数。余额只含可用部分，在途预留另列。
def upgrade() -> None:
    op.execute("""CREATE TABLE quota_accounts (
        tenant VARCHAR(40) PRIMARY KEY, title VARCHAR(64) NOT NULL,
        balance BIGINT NOT NULL CHECK (balance >= 0),
        held BIGINT NOT NULL DEFAULT 0 CHECK (held >= 0),
        rpm INT NOT NULL DEFAULT 120, tpm INT NOT NULL DEFAULT 80000
    )""")
    op.execute("""CREATE TABLE api_keys (
        app VARCHAR(48) PRIMARY KEY, title VARCHAR(64) NOT NULL,
        tenant VARCHAR(40) NOT NULL REFERENCES quota_accounts(tenant),
        digest CHAR(64) UNIQUE NOT NULL, can_read BOOLEAN NOT NULL,
        rpm INT NOT NULL DEFAULT 60, tpm INT NOT NULL DEFAULT 40000
    )""")
    op.execute("""CREATE TABLE billing_ledgers (
        rid CHAR(32) PRIMARY KEY, tenant VARCHAR(40) NOT NULL,
        app VARCHAR(48) NOT NULL, idem VARBINARY(128) NOT NULL,
        fingerprint CHAR(64) NOT NULL, state VARCHAR(32) NOT NULL,
        reserved INT NOT NULL, cost INT NOT NULL DEFAULT 0,
        detail JSON NOT NULL, created TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
        UNIQUE(tenant,idem), INDEX recent(app,created)
    )""")
    op.execute("""CREATE TABLE outbox_events (
        eid VARCHAR(64) PRIMARY KEY, rid CHAR(32) NOT NULL, body JSON NOT NULL,
        delivered BOOLEAN NOT NULL DEFAULT FALSE,
        available TIMESTAMP DEFAULT CURRENT_TIMESTAMP, INDEX todo(delivered,available)
    )""")
    # Mock 服务端的独立用量回执。中断后不一定能拿到。
    op.execute("""CREATE TABLE provider_receipts (
        rid CHAR(32) PRIMARY KEY, tokens INT NOT NULL
    )""")
