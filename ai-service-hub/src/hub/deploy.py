"""容器可选的多进程入口。父进程只做一次迁移，Worker 各自持有连接池。"""

import os
import secrets
import sys
import tempfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
from starlette.applications import Starlette
from starlette.routing import Mount

from hub.api import application
from hub.db import stores
from hub.knowledge import seed
from hub.routing import Router


# 每个 worker 启动时各自执行：建自己的连接池和模拟模型客户端，挂上平台应用。
@asynccontextmanager
async def lifespan(web: Starlette) -> AsyncGenerator[None]:
    async with (
        stores() as db,
        httpx.AsyncClient(
            base_url=os.environ["HUB_MOCK_ORIGIN"], timeout=12, trust_env=False
        ) as client,
    ):
        api = application(db, Router(client, 3))
        web.routes.append(Mount("/", app=api))
        # yield 期间 worker 处理请求；退出时关闭上面的数据库和 HTTP 客户端。
        yield


# 模块级对象，gunicorn 通过 hub.deploy:web 导入它。
web = Starlette(lifespan=lifespan)


# 热重载实验入口：先迁移和灌数据，再用 gunicorn 拉起多个 worker 进程。
async def launch(count: int) -> None:
    # 进程数限定 1 到 4 且必须是 mock 模式，避免真实额度被多进程放大。
    if not 1 <= count <= 4 or os.getenv("LLM_MODE", "mock") != "mock":
        raise ValueError("多进程实验仅支持 1 到 4 个模拟网关进程")
    async with stores() as db:
        await db.setup()
        await seed(db)
    # 所有 worker 共享一个会话签名密钥；多进程指标汇总到临时目录。
    os.environ["HUB_DEMO_SESSION"] = secrets.token_urlsafe(24)
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = tempfile.mkdtemp(prefix="hub-metrics-")
    # execv 直接替换当前进程，PID 和终端信号保持不变。
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "gunicorn",
            "hub.deploy:web",
            "--worker-class",
            "uvicorn_worker.UvicornWorker",
            "--workers",
            str(count),
            "--pid",
            "/tmp/hub-master.pid",
            # 绑定 0.0.0.0:8310 方便容器外访问，主进程号写到固定文件供重载实验读取。
            "--bind",
            "0.0.0.0:8310",
            # 优雅退出给 130 秒，比单次上游超时略长；单请求最长 150 秒。
            "--graceful-timeout",
            "130",
            "--timeout",
            "150",
        ],
    )
