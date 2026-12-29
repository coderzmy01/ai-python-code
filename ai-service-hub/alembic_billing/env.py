from alembic import context

# 由应用传入当前库的同步连接。两个库分别记录自己的迁移版本。
context.configure(connection=context.config.attributes["connection"])
with context.begin_transaction():
    context.run_migrations()
