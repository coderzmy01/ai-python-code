"""从这里跟着一次提问走到上游，再把回答逐段交给浏览器。"""

from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ai_hub.chat import DONE, ChatRequest, event, text_event
from ai_hub.providers import IncompleteStream, LLMProvider


# 一次提问对应一次转发。先拿到的文字先交出去，无须等后面几段。
async def forward(provider: LLMProvider, question: ChatRequest) -> AsyncIterator[str]:
    try:
        # 结束读取时关闭这次上游生成器，保留其他请求共用的客户端。
        async with aclosing(provider.stream(question)) as pieces:
            async for text in pieces:
                yield text_event(text)
    except httpx.HTTPStatusError as exc:
        # 这里只暴露上游状态码，避免把供应商的错误原文传回浏览器。
        message = f"上游返回 HTTP {exc.response.status_code}，本次未完成。"
    except httpx.HTTPError:
        message = "连接模型服务失败或等待超时，请检查服务。"
    except (IncompleteStream, ValidationError):
        message = "上游回答中断，未收到完整回答。"
    else:
        # 失败分支不补发正常结束标记。
        yield DONE
        return
    yield event({"error": {"message": message}})


# 由启动脚本选好上游。验证台和聊天接口共用这个应用。
def build_app(provider: LLMProvider) -> FastAPI:
    app = FastAPI(title="AI Service Hub")
    # 只认本机域名，防止 DNS 重绑定把页面请求带到别的主机。
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    # 页面启动时读一次放内存，每次 /console 不用再读盘。
    page = Path(__file__).with_name("console.html").read_text(encoding="utf-8")

    # 根路径直接跳到控制台，启动后点开地址就能用。
    @app.get("/", include_in_schema=False)
    async def home() -> RedirectResponse:
        return RedirectResponse("/console")

    # 只把运行模式写进页面，浏览器不能切换到付费服务。
    @app.get("/console", include_in_schema=False)
    async def console() -> HTMLResponse:
        return HTMLResponse(
            page.replace("__MODE__", provider.mode),
            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
        )

    # 返回响应对象之后，框架会继续迭代 forward()，每读到一条就发送一条。
    @app.post("/v1/chat/completions")
    async def chat(question: ChatRequest) -> StreamingResponse:
        return StreamingResponse(
            forward(provider, question),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store"},
        )

    return app
