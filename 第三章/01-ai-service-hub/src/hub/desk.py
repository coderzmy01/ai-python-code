"""售后工作台的独立服务。只通过平台 HTTP 接口获取回答、引用和会话。"""

import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import anyio
import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import Response

from hub import agent

# 虚构的工单。企业由工单决定，浏览器不传模型配置、密钥或其他企业标识。
CASES = {
    "1028": (
        "a",
        "周女士",
        "滚筒洗衣机 · X8",
        "洗衣机显示 E17",
        "我上个月买的洗衣机，今天启动的时候一直显示 E17，这是怎么回事？",
        "10:42",
    ),
    "1027": (
        "a",
        "顾先生",
        "洗烘一体机 · Q5",
        "安装服务预约",
        "洗衣机已经送到了，怎么预约上门安装？",
        "10:26",
    ),
    "1026": (
        "b",
        "蒋先生",
        "滚筒洗衣机 · B3",
        "洗衣机显示 E17",
        "新机启动后显示 E17，要准备什么材料？",
        "10:08",
    ),
    "1025": (
        "a",
        "沈女士",
        "滚筒洗衣机 · X8",
        "核对两个故障码",
        "机器先显示 E26，后来又报 E99，分别怎么处理？",
        "09:57",
    ),
    "1024": (
        "b",
        "徐女士",
        "干衣机 · H2",
        "退货申请",
        "我打算退货，需要提供哪些凭证？",
        "09:31",
    ),
    "1023": (
        "a",
        "陆先生",
        "洗烘一体机 · Q5",
        "询问延保政策",
        "能给我的洗衣机买五年延保吗？",
        "09:14",
    ),
}


class Draft(BaseModel):
    key: UUID
    question: str = Field(min_length=1, max_length=500)


router = APIRouter(prefix="/desk", include_in_schema=False)


@router.get("")
async def page() -> HTMLResponse:
    return HTMLResponse(
        Path(__file__).with_name("desk.html").read_text(),
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                "default-src 'self'; "
                "script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; frame-ancestors 'none';img-src data:"
            ),
        },
    )


@router.get("/cases")
async def cases() -> list[dict[str, str]]:
    return [
        dict(
            id=key,
            company="甲企业" if tenant == "a" else "乙企业",
            name=name,
            product=product,
            title=title,
            question=question,
            time=stamp,
        )
        for key, (tenant, name, product, title, question, stamp) in CASES.items()
    ]


def gateway(request: Request, ticket: str) -> httpx.AsyncClient:
    if ticket not in CASES or os.getenv("LLM_MODE", "mock") != "mock":
        raise HTTPException(404, "未找到演示工单")
    tenant = CASES[ticket][0]
    key = os.getenv("HUB_DESK_" + tenant.upper() + "_KEY", "demo-aftercare-" + tenant)
    return httpx.AsyncClient(
        base_url=request.app.state.desk_url,
        trust_env=False,
        timeout=140,
        headers={"Authorization": "Bearer " + key, "Host": "127.0.0.1"},
    )


@router.post("/{ticket}/draft")
async def draft(request: Request, ticket: str, body: Draft) -> Response:
    client = gateway(request, ticket)
    payload = dict(
        model="smart-chat",
        knowledge=True,
        library="handbook",
        stream=True,
        thread="desk-" + ticket,
        messages=[dict(role="user", content=body.question)],
    )
    upstream = client.build_request(
        "POST",
        "/v1/chat/completions",
        json=payload,
        headers={"Idempotency-Key": "desk-" + ticket + "-" + body.key.hex},
    )
    try:
        reply = await client.send(upstream, stream=True)
    except BaseException:
        await client.aclose()
        raise
    headers = {
        k: reply.headers[k]
        for k in ("X-Request-ID", "X-Operation-ID")
        if k in reply.headers
    }
    if not reply.is_success:
        async with client_cleanup(client, reply):
            await reply.aread()
            return JSONResponse(reply.json(), reply.status_code, headers)

    async def events() -> AsyncGenerator[bytes]:
        async with client_cleanup(client, reply):
            async for block in reply.aiter_bytes():
                yield block

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers=headers | {"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
    )


@asynccontextmanager
async def client_cleanup(
    client: httpx.AsyncClient, reply: httpx.Response
) -> AsyncGenerator[None]:
    try:
        yield
    finally:
        with anyio.CancelScope(shield=True):
            await reply.aclose()
            await client.aclose()


@router.get("/{ticket}/history")
async def history(request: Request, ticket: str) -> Response:
    async with gateway(request, ticket) as client:
        result = await client.get("/v1/threads/desk-" + ticket)
        return JSONResponse(result.json(), result.status_code)


@router.get("/{ticket}/reference/{rid}")
async def sources(request: Request, ticket: str, rid: str) -> Response:
    if len(rid) != 32 or not rid.isalnum():
        raise HTTPException(404, "未找到草稿")
    async with gateway(request, ticket) as client:
        result = await client.get("/v1/requests/" + rid)
        if not result.is_success:
            return JSONResponse(result.json(), result.status_code)
        item = result.json()
        if item.get("thread") != "desk-" + ticket:
            raise HTTPException(404, "未找到草稿")
        return JSONResponse(
            dict(
                sources=item["sources"],
                missing=item.get("missing", []),
                state=item["end_reason"],
                version=item["version"],
            )
        )


@router.post("/agent/start")
async def begin(request: Request, budget: int = 512) -> dict[str, str]:
    if not 1 <= budget <= 10000 or os.getenv("LLM_MODE", "mock") != "mock":
        raise HTTPException(422, "仅允许模拟任务，预算 1 至 10000 积分")
    async with agent.client(request.app.state.desk_url) as c:
        return {"run_id": await agent.start(c, budget)}


@router.post("/agent/{rid}/execute")
async def perform(request: Request, rid: UUID, interrupt: bool = False) -> agent.Record:
    async with agent.client(request.app.state.desk_url) as c:
        return await agent.execute(c, rid.hex, interrupt)


@router.post("/agent/{rid}/cancel")
async def cancel(request: Request, rid: UUID) -> Response:
    async with agent.client(request.app.state.desk_url) as c:
        r = await agent.stop(c, rid.hex, "cancelled")
        return JSONResponse(r.json(), r.status_code)


web = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
web.include_router(router)
web.state.desk_url = os.getenv("HUB_GATEWAY", "http://127.0.0.1:8310")
web.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
