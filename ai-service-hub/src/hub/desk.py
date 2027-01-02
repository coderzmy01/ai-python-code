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
# 每项是（企业、客户、产品、标题、问题、时间），页面只能用工单号来选。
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


# 生成草稿的请求体：前端生成的 UUID 当作幂等键的一部分，问题是可编辑的提问。
class Draft(BaseModel):
    key: UUID
    question: str = Field(min_length=1, max_length=500)


# 售后工作台的路由挂在前缀 /desk 下，不放进接口文档。
router = APIRouter(prefix="/desk", include_in_schema=False)


# 工作台页面：禁止缓存、页面内嵌和外部脚本，只加载本页资源。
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


# 工单列表：内部元组转成前端字段，企业字母翻成中文名。
@router.get("/cases")
async def cases() -> list[dict[str, str]]:
    return [
        dict(
            id=key,
            company=f"企业 {tenant.upper()}",
            name=name,
            product=product,
            title=title,
            question=question,
            time=stamp,
        )
        for key, (tenant, name, product, title, question, stamp) in CASES.items()
    ]


# 按工单企业选应用凭据并创建访问平台的客户端；只支持 mock 模式的演示工单。
def gateway(request: Request, ticket: str) -> httpx.AsyncClient:
    # 工单不存在或不是本地模拟模式都返回 404。
    if ticket not in CASES or os.getenv("LLM_MODE", "mock") != "mock":
        raise HTTPException(404, "未找到演示工单")
    # 企业 A 和企业 B 分别使用自己的售后应用密钥，真实密钥可由环境变量覆盖。
    tenant = CASES[ticket][0]
    key = os.getenv("HUB_DESK_" + tenant.upper() + "_KEY", "demo-aftercare-" + tenant)
    # 指向平台网关，用 127.0.0.1 作为 Host 通过域名校验，超时放宽到 140 秒。
    return httpx.AsyncClient(
        base_url=request.app.state.desk_url,
        trust_env=False,
        timeout=140,
        headers={"Authorization": "Bearer " + key, "Host": "127.0.0.1"},
    )


# 生成草稿：把工单问题发给平台，流式透传回复，并带回两个请求编号。
@router.post("/{ticket}/draft")
async def draft(request: Request, ticket: str, body: Draft) -> Response:
    client = gateway(request, ticket)
    # 用售后手册和 smart-chat；thread 按工单固定，不同工单的历史会话分开。
    payload = dict(
        model="smart-chat",
        knowledge=True,
        library="handbook",
        stream=True,
        thread="desk-" + ticket,
        messages=[dict(role="user", content=body.question)],
    )
    # 幂等键由工单号和前端 UUID 组成：同一草稿重发不重复扣费，重新生成换新 UUID。
    upstream = client.build_request(
        "POST",
        "/v1/chat/completions",
        json=payload,
        headers={"Idempotency-Key": "desk-" + ticket + "-" + body.key.hex},
    )
    # 流式打开响应；发送前出异常要关掉客户端，避免连接泄漏。
    try:
        reply = await client.send(upstream, stream=True)
    except BaseException:
        await client.aclose()
        raise
    # 只把两个请求编号透传给页面，其余平台响应头不暴露。
    headers = {
        k: reply.headers[k]
        for k in ("X-Request-ID", "X-Operation-ID")
        if k in reply.headers
    }
    # 平台返回非 2xx 时读完响应体原样透传，并清理客户端和上游响应。
    if not reply.is_success:
        async with client_cleanup(client, reply):
            await reply.aread()
            return JSONResponse(reply.json(), reply.status_code, headers)

    # 成功时逐块转发 SSE；正常结束或浏览器断开都靠 client_cleanup 收尾。
    async def events() -> AsyncGenerator[bytes]:
        async with client_cleanup(client, reply):
            async for block in reply.aiter_bytes():
                yield block

    # 禁止代理缓冲和缓存，浏览器才能逐段看到文字。
    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers=headers | {"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
    )


@asynccontextmanager
# 统一清理：先关上游响应再关客户端；shield 保证浏览器断开时也能执行完。
async def client_cleanup(
    client: httpx.AsyncClient, reply: httpx.Response
) -> AsyncGenerator[None]:
    try:
        yield
    finally:
        with anyio.CancelScope(shield=True):
            await reply.aclose()
            await client.aclose()


# 查这张工单的会话历史，直接把平台接口的结果和状态码透传给页面。
@router.get("/{ticket}/history")
async def history(request: Request, ticket: str) -> Response:
    async with gateway(request, ticket) as client:
        result = await client.get("/v1/threads/desk-" + ticket)
        return JSONResponse(result.json(), result.status_code)


# 查某次草稿引用的条款；先校验业务编号格式，再确认它属于当前工单。
@router.get("/{ticket}/reference/{rid}")
async def sources(request: Request, ticket: str, rid: str) -> Response:
    # 业务编号固定为 32 位字母数字，格式不对直接 404。
    if len(rid) != 32 or not rid.isalnum():
        raise HTTPException(404, "未找到草稿")
    async with gateway(request, ticket) as client:
        result = await client.get("/v1/requests/" + rid)
        # 平台查不到时原样返回它的状态码。
        if not result.is_success:
            return JSONResponse(result.json(), result.status_code)
        item = result.json()
        # 业务编号必须属于当前工单，防止拿别的工单编号查看引用。
        if item.get("thread") != "desk-" + ticket:
            raise HTTPException(404, "未找到草稿")
        # 只返回页面需要的引用、缺失条款、结束原因和版本。
        return JSONResponse(
            dict(
                sources=item["sources"],
                missing=item.get("missing", []),
                state=item["end_reason"],
                version=item["version"],
            )
        )


# 启动演示 Agent 任务：只允许 mock 模式，预算限制在 1 到 10000 积分。
@router.post("/agent/start")
async def begin(request: Request, budget: int = 512) -> dict[str, str]:
    if not 1 <= budget <= 10000 or os.getenv("LLM_MODE", "mock") != "mock":
        raise HTTPException(422, "仅允许模拟任务，预算 1 至 10000 积分")
    async with agent.client(request.app.state.desk_url) as c:
        return {"run_id": await agent.start(c, budget)}


# 执行任务；interrupt=true 模拟最后一步中断，用来观察待核对账单。
@router.post("/agent/{rid}/execute")
async def perform(request: Request, rid: UUID, interrupt: bool = False) -> agent.Record:
    async with agent.client(request.app.state.desk_url) as c:
        return await agent.execute(c, rid.hex, interrupt)


# 取消任务：把任务标成 cancelled，平台不再接受后续步骤。
@router.post("/agent/{rid}/cancel")
async def cancel(request: Request, rid: UUID) -> Response:
    async with agent.client(request.app.state.desk_url) as c:
        r = await agent.stop(c, rid.hex, "cancelled")
        return JSONResponse(r.json(), r.status_code)


# 独立的 FastAPI 应用，不暴露文档接口，默认网关地址可用 HUB_GATEWAY 覆盖。
web = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
web.include_router(router)
web.state.desk_url = os.getenv("HUB_GATEWAY", "http://127.0.0.1:8310")
web.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
