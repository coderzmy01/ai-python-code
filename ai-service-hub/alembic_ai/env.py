# PostgreSQL 主库迁移入口：应用把同步连接放进 config.attributes，这里只负责执行迁移。

from alembic import context

# 由应用传入当前库的同步连接。两个库分别记录自己的迁移版本。
context.configure(connection=context.config.attributes["connection"])
with context.begin_transaction():
    context.run_migrations()
