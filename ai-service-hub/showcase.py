"""启动完整参考平台，默认同时启动本地的 Celery Worker 和 Beat。

单机运行时 API 和模拟模型在同一进程；容器里分别由 Compose 启动。
"""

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
    # real 模式不启模拟模型，由网关按配置调用真实供应商。
    if profiles.live():
        yield ""
    # 容器里模拟模型是独立服务，这个变量指向它的内网地址。
    elif host := os.getenv("HUB_MOCK_ORIGIN"):
        yield host
    else:
        # 默认单机：模拟模型起在平台进程内，退出时随上下文关闭。
        async with serve(model_server(db)) as provider:
            yield provider


@asynccontextmanager
async def platform_server(port: int = 0, slots: int = 3) -> AsyncGenerator[str]:
    # 每次启动先建表；mock 模式再写入演示手册和初始路由。
    async with stores() as db:
        await db.setup()
        if not profiles.live():
            await seed(db)
        async with (
            upstream(db) as provider,
            httpx.AsyncClient(base_url=provider, trust_env=False, timeout=12) as client,
        ):
            # 网关持有共享客户端和主模型并发名额，所有请求走这一处。
            api = application(db, Router(client, slots))
            # 单机 mock 才挂售后工作台；容器里模拟模型走独立服务，不需要它。
            if not profiles.live() and not os.getenv("HUB_MOCK_ORIGIN"):
                api.include_router(desk.router)
            async with serve(
                api,
                port,
                # 容器里监听 0.0.0.0 供 Nginx 访问；本机只监听回环地址。
                "0.0.0.0" if os.getenv("HUB_IN_CONTAINER") == "1" else "127.0.0.1",
            ) as url:
                # 端口为 0 时由系统分配，拿到实际地址后再回填给工作台。
                api.state.desk_url = url
                yield url


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8310)
    # 容器里 Celery 是独立容器，本进程只留 API 等退出。
    parser.add_argument("--external-worker", action="store_true")
    # 只启动模拟模型，供容器里的 API 通过 HUB_MOCK_ORIGIN 连接。
    parser.add_argument("--provider-only", action="store_true")
    args = parser.parse_args()
    if args.provider_only:
        # 模拟模型没有真实供应商密钥，只能在 mock 模式运行。
        if os.getenv("LLM_MODE", "mock") != "mock":
            parser.error("模拟模型只能在 mock 模式启动")
        async with (
            stores() as db,
            serve(
                model_server(db),
                args.port,
                # 容器里监听 0.0.0.0 供 Nginx 访问；本机只监听回环地址。
                "0.0.0.0" if os.getenv("HUB_IN_CONTAINER") == "1" else "127.0.0.1",
            ),
        ):
            await asyncio.Event().wait()
        return
    # 模式写错直接退出，不默默退回 mock。
    if os.getenv("LLM_MODE", "mock") not in ("mock", "real"):
        parser.error("LLM_MODE 仅支持 mock 或 real")
    if args.external_worker and int(os.getenv("HUB_WORKERS", "0")):
        from hub.deploy import launch

        # 多进程热重载实验：交给 gunicorn 拉起 N 个 worker，本进程被替换。
        await launch(int(os.environ["HUB_WORKERS"]))
        return
    async with platform_server(args.port) as url:
        mode = os.getenv("LLM_MODE", "mock")
        # 启动后直接打印可访问的控制台地址，方便从终端点开。
        print(f"LLM_MODE={mode} · 平台控制台 {url}/console", flush=True)
        if args.external_worker:
            # 不启动本地 worker，只保持 API 运行直到收到退出信号。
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
                # -B 内嵌 Beat，定时核对和补投审计都靠它触发。
                "-B",
                "--schedule",
                str(Path(folder) / "beat"),
                "--concurrency",
                "2",
                # 只订阅项目用到的四类队列，避免默认队列混入其他任务。
                "-Q",
                "doc_ingest,outbox_sync,reconcile,dlq",
                "--loglevel",
                "WARNING",
                "--without-gossip",
                "--without-mingle",
            )
            try:
                # worker 异常退出时把错误抛出来，不让 API 独自空转。
                if await worker.wait():
                    raise RuntimeError("Celery 启动失败")
            finally:
                # 平台退出时回收子进程，避免留下孤儿 worker。
                if worker.returncode is None:
                    worker.terminate()
                    await worker.wait()


if __name__ == "__main__":
    # Ctrl+C 是约定的退出方式，不打印堆栈。
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
