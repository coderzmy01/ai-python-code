"""本地模型服务，和网关监听不同的 HTTP 端口。"""

import asyncio
from collections.abc import AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from ai_hub.chat import DONE, ChatRequest, text_event

# 这是实验材料。无论怎么改问题，模拟服务都按同一顺序发这两句话。
FIRST = "您好，请问您的设备型号是什么？"
SECOND = "\n麻烦您再拍一张显示 E17 的照片发给我。"


# 网关发来一次请求，就创建一个新的异步生成器。
async def generate(question: ChatRequest) -> AsyncIterator[str]:
    # 模型还没给出第一段正文。页面此时可以显示等待状态。
    await asyncio.sleep(question.mock_ttft_ms / 1000)
    yield text_event(FIRST)

    # 此时第一句已经交出去了，第二句仍在模型服务这里等。
    # 等待时间用 mock_chunk_ms 控制，便于观察段与段之间的停顿。
    await asyncio.sleep(question.mock_chunk_ms / 1000)
    if question.mock_fault == "interrupt":
        # 故意省略第二句和正常结束标记，模拟模型中途停止输出。
        return

    yield text_event(SECOND)
    yield DONE


# 模拟模型只接收来自本机的请求。服务由 demo.py 启动。
def build_model() -> FastAPI:
    app = FastAPI(title="本地模拟模型")

    # 429、500 出现在发送模型响应头之前。正常路径才开始逐段回复。
    # 路径固定，由 MockProvider 用模型地址拼出完整请求。
    @app.post("/generate")
    async def reply(question: ChatRequest) -> StreamingResponse:
        if question.mock_fault in ("429", "500"):
            raise HTTPException(status_code=int(question.mock_fault))
        return StreamingResponse(generate(question), media_type="text/event-stream")

    return app
