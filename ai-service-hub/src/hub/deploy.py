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
        yield


web = Starlette(lifespan=lifespan)


async def launch(count: int) -> None:
    if not 1 <= count <= 4 or os.getenv("LLM_MODE", "mock") != "mock":
        raise ValueError("多进程实验仅支持 1 到 4 个模拟网关进程")
    async with stores() as db:
        await db.setup()
        await seed(db)
    os.environ["HUB_DEMO_SESSION"] = secrets.token_urlsafe(24)
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = tempfile.mkdtemp(prefix="hub-metrics-")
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
            "--bind",
            "0.0.0.0:8310",
            "--graceful-timeout",
            "130",
            "--timeout",
            "150",
        ],
    )
