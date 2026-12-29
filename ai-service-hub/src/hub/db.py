"""平台与任务进程都从这里建立自己的连接池。"""

import hashlib
import json
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from alembic import command
from alembic.config import Config
from redis.asyncio import Redis
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

type Row = dict[str, Any]
ROOT = Path(__file__).resolve().parents[2]
HOST = os.getenv("HUB_REDIS", "redis://127.0.0.1:16331")
# 课堂账号只用于回环地址下的模拟企业。销售助手无权读售后手册。
APPS = {
    "agent-a": ("a", "甲企业", "售后 Agent", True),
    "aftercare-a": ("a", "甲企业", "售后工作台", True),
    "aftercare-b": ("b", "乙企业", "售后工作台", True),
    "support": ("a", "甲企业", "客服助手", True),
    "sales": ("a", "甲企业", "销售助手", False),
    "service": ("b", "乙企业", "售后助手", True),
    "trainer": ("a", "甲企业", "培训主管", True),
    "trainer3": ("a", "甲企业", "培训主管三", True),
    "trainer2": ("a", "甲企业", "培训主管二", True),
}


# SQL 参数只通过绑定传递，查询结果转成有列名的字典。
async def rows(c: AsyncConnection, sql: str, **params: Any) -> list[Row]:
    result = await c.execute(text(sql), params)
    return [dict(r) for r in result.mappings()] if result.returns_rows else []


async def one(c: AsyncConnection, sql: str, **params: Any) -> Row:
    result = await rows(c, sql, **params)
    return result[0] if result else {}


# 规范化后再算摘要，避免相同请求因 JSON 键顺序不同而冲突。
def encode(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# 连接由外层事务管理，分别升级两个独立的库。
def migrate(c: Connection, folder: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(ROOT / folder))
    config.attributes["connection"] = c
    command.upgrade(config, "head")


@dataclass
class Stores:
    pg: AsyncEngine
    bill: AsyncEngine
    cache: Redis

    # redis-py 同步与异步客户端共用部分声明，在此收窄动态命令边界。
    async def command(self, *args: str | int) -> Any:
        execute = cast(Any, self.cache.execute_command)  # pyright: ignore[reportUnknownMemberType]
        return await execute(*args)

    # 重启不重置额度、文档与密钥。
    async def setup(self) -> None:
        mode = os.getenv("LLM_MODE", "mock")

        # 管理权限、共享额度、文档和队列均以部署为边界。禁止 mock 与 real 共库。
        async def ensure_mode(c: AsyncConnection, sql: str) -> None:
            await rows(c, sql, m=mode)
            if (await one(c, "SELECT mode FROM platform_mode WHERE id=1"))[
                "mode"
            ] != mode:
                raise ValueError("模拟和真实模式须使用各自独立的数据服务")

        async with self.pg.begin() as c:
            await c.run_sync(migrate, "alembic_ai")
            await ensure_mode(
                c, "INSERT INTO platform_mode VALUES(1,:m) ON CONFLICT DO NOTHING"
            )
        async with self.bill.begin() as c:
            await c.run_sync(migrate, "alembic_billing")
            await ensure_mode(c, "INSERT IGNORE INTO platform_mode VALUES(1,:m)")
            apps = APPS if os.getenv("LLM_MODE", "mock") == "mock" else {}
            for app, (tenant, company, title, can_read) in apps.items():
                await rows(
                    c,
                    """INSERT IGNORE INTO quota_accounts
                    (tenant,title,balance) VALUES(:t,:n,100000)""",
                    t=tenant,
                    n=company,
                )
                await rows(
                    c,
                    """INSERT IGNORE INTO api_keys
                    (app,title,tenant,digest,can_read,libraries,priority)
                    VALUES(:a,:n,:t,:d,:r,:libs,:priority)""",
                    priority=app
                    in ("support", "service", "aftercare-a", "aftercare-b"),
                    libs="handbook"
                    if app.startswith("aftercare-") or app == "agent-a"
                    else "handbook,manual"
                    if can_read
                    else "manual",
                    a=app,
                    n=title,
                    t=tenant,
                    d=digest("demo-" + app),
                    r=can_read,
                )
        await self.command("SET", "platform:mode", mode, "NX")
        if await self.command("GET", "platform:mode") != mode:
            raise ValueError("请为当前模式使用独立 Redis")
        await self.command("PING")


# Worker 每次在自己的事件循环内打开和释放，不继承 API 的连接。
@asynccontextmanager
async def stores() -> AsyncGenerator[Stores]:
    pg = create_async_engine(
        os.getenv("HUB_PG", "postgresql+asyncpg://hub:classroom@127.0.0.1:15431/hub"),
        pool_pre_ping=True,
        pool_size=3,
        max_overflow=0,
    )
    bill = create_async_engine(
        os.getenv(
            "HUB_MYSQL",
            "mysql+aiomysql://hub:classroom@127.0.0.1:13331/hub?charset=utf8mb4",
        ),
        pool_pre_ping=True,
        pool_size=3,
        max_overflow=0,
    )
    cache = Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
        HOST + "/0", decode_responses=True, socket_connect_timeout=1, socket_timeout=5
    )
    try:
        yield Stores(pg, bill, cache)
    finally:
        await cache.aclose()
        await pg.dispose()
        await bill.dispose()
