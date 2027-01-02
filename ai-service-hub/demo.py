"""用一个命令启动网关和本地模拟模型。按 Ctrl+C 一起退出。"""

import argparse
import asyncio
import errno
import os
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress

import httpx
import uvicorn
from fastapi import FastAPI
from pydantic import SecretStr

from ai_hub.app import build_app
from ai_hub.mock import build_model
from ai_hub.providers import DeepSeekProvider, LLMProvider, MockProvider


# 模型和网关分开监听。测试用端口 0，让操作系统分配空闲端口。
@asynccontextmanager
async def serve(
    app: FastAPI, port: int = 0, host: str = "127.0.0.1"
) -> AsyncGenerator[str]:
    # uvicorn 用 h11 只处理 HTTP，不接 WebSocket；关掉访问日志，停止时最多等 2 秒。
    config = uvicorn.Config(
        app,
        http="h11",
        ws="none",
        log_level="error",
        log_config=None,
        timeout_graceful_shutdown=2,
    )
    server = uvicorn.Server(config)
    # 自己先绑定端口：既能发现端口被占用，也能在绑定成功后才启动服务。
    with socket.socket() as sock:
        try:
            sock.bind((host, port))
        except OSError as exc:
            # 只处理指定端口被占用的情况。其他错误保留原始信息。
            if host != "127.0.0.1" or port == 0 or exc.errno != errno.EADDRINUSE:
                raise
            # 直接绑定到空闲端口，后面用实际端口生成页面地址。
            sock.bind(("127.0.0.1", 0))
            print(f"端口 {port} 已被占用，已切换到空闲端口。")
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            # 等应用就绪再发请求，把启动开销留在计时区间外。
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("服务启动失败")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            # 收到退出信号：通知 uvicorn 停止，并等它的任务真正结束。
            server.should_exit = True
            await task


# 默认启动本地模型。写错模式或忘记密钥时，不发请求也不悄悄换模式。
@asynccontextmanager
async def upstream(client: httpx.AsyncClient, mode: str) -> AsyncGenerator[LLMProvider]:
    # mock 模式在本机起一个模拟模型服务，退出上下文时自动关闭。
    if mode == "mock":
        async with serve(build_model()) as model_url:
            yield MockProvider(client, model_url)
    # real 模式要求显式配置密钥，缺密钥直接报错，不悄悄降级成 mock。
    elif mode == "real":
        key = os.getenv("DEEPSEEK_API_KEY", "").strip()
        if not key:
            raise ValueError("real 模式需要设置 DEEPSEEK_API_KEY")
        yield DeepSeekProvider(client, SecretStr(key))
    # 模式值只有这两种，写错就拒绝启动。
    else:
        raise ValueError("LLM_MODE 只能是 mock 或 real")


# 和 2.6 一样，由脚本管理共享客户端。网关退出后再关模型和客户端。
@asynccontextmanager
async def run_hub(mode: str, port: int = 0) -> AsyncGenerator[str]:
    async with (
        # 共享一个 HTTP 客户端，模拟模型和网关都复用它；退出时按相反顺序关闭。
        httpx.AsyncClient(trust_env=False, timeout=60) as client,
        upstream(client, mode) as provider,
        serve(build_app(provider), port) as url,
    ):
        yield url


# 页面地址取自实际监听的端口。保持事件循环运行，直到收到退出信号。
async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    # 默认端口 8301，取 0 时由系统分配空闲端口。
    parser.add_argument("--port", type=int, default=8301, help="验证台端口")
    args = parser.parse_args()
    # 端口超出合法范围时直接让 argparse 报错退出。
    if not 0 <= args.port <= 65535:
        parser.error("端口号应在 0 到 65535 之间")
    # 默认 mock，不会误连真实供应商。
    mode = os.getenv("LLM_MODE", "mock")
    try:
        async with run_hub(mode, args.port) as url:
            if mode == "mock":
                print("LLM_MODE=mock · 本地模拟，不调用外部模型")
            else:
                print("LLM_MODE=real · 消息将发送到 DeepSeek，可能产生费用")
            print(f"请打开 {url}/console，按 Ctrl+C 退出", flush=True)
            # 保持事件循环运行，直到收到退出信号。
            await asyncio.Event().wait()
    except ValueError as exc:
        # 配置错误转成命令行错误提示，不抛整段堆栈。
        parser.error(str(exc))


if __name__ == "__main__":
    # Ctrl+C 是约定的退出方式，不显示堆栈。
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
