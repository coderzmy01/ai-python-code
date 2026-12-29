"""启动完整参考平台，默认同时启动本地的 Celery Worker 和 Beat。"""

import argparse
import asyncio
import os
import sys
import tempfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx

from demo import serve
from hub import desk, profiles
from hub.api import application
from hub.db import Stores, stores
from hub.knowledge import seed
from hub.routing import Router, model_server


# 单机演示共管进程，容器部署使用内网地址。真实模式只调用配置好的服务。
@asynccontextmanager
async def upstream(db: Stores) -> AsyncGenerator[str]:
    if profiles.live():
        yield ""
    elif host := os.getenv("HUB_MOCK_ORIGIN"):
        yield host
    else:
        async with serve(model_server(db)) as provider:
            yield provider


@asynccontextmanager
async def platform_server(port: int = 0, slots: int = 3) -> AsyncGenerator[str]:
    async with stores() as db:
        await db.setup()
        if not profiles.live():
            await seed(db)
        async with (
            upstream(db) as provider,
            httpx.AsyncClient(base_url=provider, trust_env=False, timeout=12) as client,
        ):
            api = application(db, Router(client, slots))
            if not profiles.live() and not os.getenv("HUB_MOCK_ORIGIN"):
                api.include_router(desk.router)
            async with serve(
                api,
                port,
                "0.0.0.0" if os.getenv("HUB_IN_CONTAINER") == "1" else "127.0.0.1",
            ) as url:
                api.state.desk_url = url
                yield url


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8310)
    parser.add_argument("--external-worker", action="store_true")
    parser.add_argument("--provider-only", action="store_true")
    args = parser.parse_args()
    if args.provider_only:
        if os.getenv("LLM_MODE", "mock") != "mock":
            parser.error("模拟模型只能在 mock 模式启动")
        async with (
            stores() as db,
            serve(
                model_server(db),
                args.port,
                "0.0.0.0" if os.getenv("HUB_IN_CONTAINER") == "1" else "127.0.0.1",
            ),
        ):
            await asyncio.Event().wait()
        return
    if os.getenv("LLM_MODE", "mock") not in ("mock", "real"):
        parser.error("LLM_MODE 仅支持 mock 或 real")
    if args.external_worker and int(os.getenv("HUB_WORKERS", "0")):
        from hub.deploy import launch

        await launch(int(os.environ["HUB_WORKERS"]))
        return
    async with platform_server(args.port) as url:
        mode = os.getenv("LLM_MODE", "mock")
        print(f"LLM_MODE={mode} · 平台控制台 {url}/console", flush=True)
        if args.external_worker:
            await asyncio.Event().wait()
            return
        with tempfile.TemporaryDirectory() as folder:
            # 一个命令管理教学环境的生命周期，退出时不留下 Beat 的进度文件。
            worker = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "celery",
                "-A",
                "hub.jobs:worker",
                "worker",
                "-B",
                "--schedule",
                str(Path(folder) / "beat"),
                "--concurrency",
                "2",
                "-Q",
                "doc_ingest,outbox_sync,reconcile,dlq",
                "--loglevel",
                "WARNING",
                "--without-gossip",
                "--without-mingle",
            )
            try:
                if await worker.wait():
                    raise RuntimeError("Celery 启动失败")
            finally:
                if worker.returncode is None:
                    worker.terminate()
                    await worker.wait()


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
