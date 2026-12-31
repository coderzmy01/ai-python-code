"""应用通过 Bearer 凭据调用 API。实验管理员入口只供本机控制台使用。"""

import asyncio
import json
import os
import secrets
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ai_hub.chat import event
from hub import billing, control, corpus, jobs, knowledge, profiles, runs
from hub.arrival import Arrival
from hub.db import ROOT, Row, Stores, digest, one, rows
from hub.routing import Chat, Router
from hub.service import Operation, failure_message


# 检索请求：指定资料库、查询文本，debug 开关决定是否返回候选明细。
class Query(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    library: str = Field(default="manual", pattern="^[a-z0-9_-]{1,32}$")
    debug: bool = False
    query: str = Field(min_length=1, max_length=512)


# 试用名单的请求体，最多 100 个成员编号。
class Audience(BaseModel):
    readers: list[str] = Field(default_factory=list, max_length=100)


# 上传手册的请求体；fault=true 用于模拟切片失败，只在 mock 模式生效。
class Upload(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=40000)
    fault: bool = False


# 控制台和应用共用数据。示例域只监听本机，不把控制台当成公网管理系统。
def application(db: Stores, router: Router) -> FastAPI:
    # 组装整个应用：中间件、异常处理、鉴权依赖、业务路由和管理路由。
    api = FastAPI(title="AI Service Hub")
    api.add_middleware(Arrival, db=db)
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    # real 模式强制要求至少 24 字符的管理员令牌；mock 模式没配会自动生成。
    token = os.getenv("HUB_ADMIN_TOKEN", "")
    if profiles.live() and len(token) < 24:
        raise ValueError("real 模式必须配置至少 24 字符的 HUB_ADMIN_TOKEN")
    # 本地演示时把令牌写进页面方便直接操作；配了正式令牌就不下发到浏览器。
    public_demo = not token
    token = token or os.getenv("HUB_DEMO_SESSION") or secrets.token_urlsafe(24)

    # 业务抛出的 HTTPException 也把原因写进入站追踪，再交回默认处理器。
    @api.exception_handler(HTTPException)
    async def rejected(request: Request, exc: HTTPException) -> Response:
        if trace := getattr(request.state, "arrival", None):
            trace["reason"] = str(exc.detail)[:128]
        return await http_exception_handler(request, exc)

    # 数据库异常统一返回 503，不把 SQL 细节暴露给调用方。
    @api.exception_handler(SQLAlchemyError)
    async def database_unavailable(
        request: Request, exc: SQLAlchemyError
    ) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "数据库暂不可用"})

    # Redis 不可用同样返回 503。
    @api.exception_handler(RedisError)
    async def unavailable(request: Request, exc: RedisError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "限流服务暂不可用"})

    # 参数校验失败只返回统一提示，不泄露内部模型结构。
    @api.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422, content={"detail": "请检查字段、类型和范围"}
        )

    # 认证依赖：读取 Bearer 密钥和可选的成员密钥，解析出企业、应用和成员。
    async def identity(
        request: Request,
        authorization: str = Header(""),
        x_member_key: str = Header(""),
    ) -> Row:
        start = time.monotonic()
        app = await billing.identify(db, authorization, x_member_key)
        if trace := getattr(request.state, "arrival", None):
            trace.update(a=app["app"], who=app["actor"])
        # 鉴权耗时交给 Operation 记进阶段统计。
        app["auth_ms"] = round((time.monotonic() - start) * 1000, 1)
        return app

    # 管理入口鉴权：先认全局管理员令牌，再认企业管理员成员密钥。
    async def local(request: Request, x_console: str = Header("")) -> None:
        request.state.team = ""
        # 用 compare_digest 比较令牌，避免按字符逐位猜测。
        if secrets.compare_digest(x_console.encode(), token.encode()):
            return
        async with db.bill.connect() as c:
            member = await one(
                c,
                """SELECT tenant FROM members WHERE digest=:d
                AND role='admin' AND enabled""",
                d=digest(x_console),
            )
        # 企业管理员不能访问全局配置和跨企业接口，这些仍要全局管理员令牌。
        if not member or request.url.path.startswith(
            (
                "/lab/routes",
                "/lab/reconcile",
                "/lab/adjust",
                "/lab/progress",
                "/lab/providers",
                "/lab/health",
                "/lab/tenants",
            )
        ):
            raise HTTPException(403, "请使用有效的管理员凭据")
        request.state.team = member["tenant"]
        # 路径里带企业时，只能操作自己所在企业。
        if request.path_params.get("tenant", member["tenant"]) != member["tenant"]:
            raise HTTPException(403, "无权管理其他企业")

    # 管理路由统一挂在 /lab 下，全部经过 local 鉴权。
    admin = APIRouter(prefix="/lab", dependencies=[Depends(local)])

    # 首页直接跳到控制台。
    @api.get("/", include_in_schema=False)
    async def home() -> RedirectResponse:
        return RedirectResponse("/console")

    # 控制台页面：注入管理员令牌和当前模式，并禁止缓存和页面内嵌。
    @api.get("/console", include_in_schema=False)
    async def console() -> HTMLResponse:
        html = Path(__file__).with_name("console.html").read_text(encoding="utf-8")
        return HTMLResponse(
            html.replace("__CONSOLE__", token if public_demo else "").replace(
                "__MODE__", "real" if profiles.live() else "mock"
            ),
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'self'; "
                "script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'",
            },
        )

    # 就绪检查：3 秒内确认 PostgreSQL、MySQL 和 Redis 都可用，否则返回 503。
    @api.get("/ready")
    async def ready() -> Row:
        try:
            async with (
                asyncio.timeout(3),
                db.pg.connect() as pg,
                db.bill.connect() as my,
            ):
                await one(pg, "SELECT 1")
                await one(my, "SELECT 1")
                await db.command("PING")
        except (TimeoutError, RedisError, SQLAlchemyError, OSError) as exc:
            raise HTTPException(503, "数据服务暂不可用") from exc
        return dict(ready=True)

    # 故障工单：返回内置隔离工单；带 code 和 choice 时只判对错，不返回答案。
    @admin.get("/health/incidents")
    async def cases(code: str = "", choice: int | None = None) -> Row:
        # 只有 mock 模式且样例文件存在时才提供。
        path = ROOT / "samples" / "incidents-mock.json"
        if profiles.live() or not path.is_file():
            return {}
        info: Row = json.loads(path.read_text(encoding="utf8"))
        # 判题直接返回对错和理由；其他工单先把答案和理由从返回体里去掉。
        for case in info["cases"]:
            if case["code"] == code and choice is not None:
                return dict(
                    correct=case["answer"] == choice,
                    reason=case["reason"] if case["answer"] == choice else "",
                )
            case.pop("reason")
            case.pop("answer")
        return info

    # 排队与缓存对照报告，去掉逐条记录只留汇总。
    @admin.get("/health/mix")
    async def spread() -> Row:
        path = ROOT / "samples" / "mix-mock.json"
        if profiles.live() or not path.is_file():
            return {}
        result: Row = json.loads(path.read_text(encoding="utf8"))
        for group in result["groups"]:
            group.pop("records", None)
        return result

    # 部署对照报告，同样去掉逐条记录。
    @admin.get("/health/comparison")
    async def comparison() -> Row:
        path = ROOT / "samples" / "comparison-mock.json"
        if not profiles.live() and path.is_file():
            result: Row = json.loads(path.read_text(encoding="utf-8"))
            for group in result["groups"]:
                group.pop("records", None)
            return result
        return {}

    # 故障演练报告。
    @admin.get("/health/drills")
    async def report() -> Row:
        path = ROOT / "samples" / "drills-mock.json"
        if not profiles.live() and path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        return {}

    # 运行看板：文档任务、未投递审计、队列积压，以及 worker 和 scheduler 是否存活。
    @admin.get("/health")
    async def health() -> Row:
        async with db.pg.connect() as c:
            tasks = await one(
                c,
                """SELECT
                COUNT(*) FILTER(WHERE status='building') AS building,
                COUNT(*) FILTER(WHERE status='failed') AS failed
                FROM document_versions""",
            )
        async with db.bill.connect() as c:
            backlog = await one(
                c, "SELECT COUNT(*) AS outbox FROM outbox_events WHERE delivered=0"
            )
        return dict(
            **tasks,
            **backlog,
            queues=await jobs.queues(),
            worker=bool(await db.command("EXISTS", "jobs:worker")),
            scheduler=bool(await db.command("EXISTS", "jobs:scheduler")),
        )

    # Prometheus 指标；多进程部署时从共享目录汇总各 worker 的计数。
    @api.get("/metrics")
    async def metrics() -> Response:
        if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
            from prometheus_client import CollectorRegistry, multiprocess

            registry = CollectorRegistry()
            multiprocess.MultiProcessCollector(registry)
            return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    # 返回当前凭据对应的身份信息，接入方用它检查配置是否正确。
    @api.get("/v1/identity")
    async def who(app: Annotated[Row, Depends(identity)]) -> Row:
        return {
            "mode": "real" if profiles.live() else "mock",
            **{
                k: app[k]
                for k in ("tenant", "app", "actor", "role", "libraries", "routes")
            },
        }

    @api.post("/v1/runs")
    async def start(plan: runs.Plan, app: Annotated[Row, Depends(identity)]) -> Row:
        return await runs.create(db, app, plan)

    # 查询任务汇总，只能看当前身份创建的任务。
    @api.get("/v1/runs/{rid}")
    async def task(rid: str, app: Annotated[Row, Depends(identity)]) -> Row:
        async with db.bill.connect() as c:
            return await runs.summary(c, await runs.owned(c, rid, app))

    # 提交任务终态：completed、cancelled 或 failed。
    @api.post("/v1/runs/{rid}/finish")
    async def end(
        rid: str, body: runs.Finish, app: Annotated[Row, Depends(identity)]
    ) -> Row:
        return await runs.finish(db, rid, app, body)

    # 控制台查看某企业的任务总览。
    @admin.get("/runs/{tenant}")
    async def timeline(tenant: control.Tenant, run_id: str = "") -> Row:
        return await runs.overview(db, tenant, run_id)

    # 聊天主接口：先校验与预留，再按 stream 选择流式返回或一次性返回。
    @api.post("/v1/chat/completions")
    async def chat(
        request: Request,
        body: Chat,
        app: Annotated[Row, Depends(identity)],
        idempotency_key: str | None = Header(None),
    ) -> Response:
        # 入站追踪对象由 Arrival 中间件创建；新业务的业务编号沿用入站编号。
        inbound = request.state.arrival
        op = Operation(db, router, app, body, inbound["q"])
        # 没带幂等键就用业务编号兜底；校验、缓存、限流和预留都在 prepare 里。
        await op.prepare(op.rid if idempotency_key is None else idempotency_key)
        # 入站记录标记为已受理或回放；重放时 item 里保留的是原业务编号。
        inbound["outcome"] = "replay" if op.replay else "accepted"
        # X-Request-ID 是本次入站编号，X-Operation-ID 是业务编号；
        # 关闭代理缓冲，Nginx 才能边收边转 SSE。
        headers = {
            "X-Request-ID": op.rid,
            "X-Operation-ID": op.item["rid"],
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        }
        # 流式返回 SSE 生成器，真正的生成和结算发生在迭代过程中。
        if body.stream:
            return StreamingResponse(
                op.events(), media_type="text/event-stream", headers=headers
            )
        # 非流式：把生成器读空，收集完整回答和最终状态。
        async for _ in op.parts():
            pass
        # 失败时超时类返回 504，其他返回 502，响应头仍带同一个业务编号。
        if op.item["end_reason"] != "completed":
            reason = op.item["end_reason"]
            return JSONResponse(
                {"error": {"code": reason, "message": failure_message(reason)}},
                504 if reason.endswith("_timeout") else 502,
                headers,
            )
        # 正常结果按 Chat Completions 结构返回；缺用量时 usage 字段为空。
        reply = {"role": "assistant", "content": op.item["answer"]}
        return JSONResponse(
            dict(
                op.envelope(),
                object="chat.completion",
                choices=[dict(index=0, message=reply, finish_reason="stop")],
                usage={
                    "total_tokens": op.item["tokens"],
                    "prompt_tokens": op.item.get("input_tokens"),
                    "completion_tokens": op.item.get("output_tokens"),
                },
            ),
            headers=headers,
        )

    # 检索接口：按凭据对应的生效版本查片段，debug 时才返回候选排名明细。
    @api.post("/v1/retrieve")
    async def search(body: Query, app: Annotated[Row, Depends(identity)]) -> Row:
        version = await knowledge.effective(db, app, body.library)
        result = await knowledge.inspect(
            db, knowledge.scope(app["tenant"], body.library), version, body.query
        )
        if not body.debug:
            result.pop("candidates")
        return result

    # 应用只读自己的结果。同一企业的销售不能查客服记录。
    @api.get("/v1/requests/{rid}")
    async def detail(rid: str, app: Annotated[Row, Depends(identity)]) -> Row:
        # 只按本应用查流水，查不到直接 404。
        async with db.bill.connect() as c:
            row = await one(
                c,
                """SELECT * FROM billing_ledgers
                WHERE app=:a AND rid=:r""",
                a=app["app"],
                r=rid,
            )
            if not row:
                raise HTTPException(404, "无此记录")
            item = billing.unpack(row)
            # 成员还要核对操作者一致，同应用不同成员不能互查。
            if item.get("actor", "") != app["actor"]:
                raise HTTPException(404, "无此记录")
            # 带知识库版本的记录再核一次读权限，无权读该库时直接拒绝。
            if item.get("version"):
                await knowledge.effective(db, app, item.get("library", "manual"))
            # 附上同一业务编号下的每次入站请求，重发会有多条。
            item["requests"] = await rows(
                c,
                """SELECT request_id,outcome,status,reason,created FROM
                inbound WHERE rid=:r ORDER BY created LIMIT 100""",
                r=rid,
            )
            # 用业务键核对实际结算数，避免从模型尝试的次数推测账单。
            counts = await one(
                c,
                """SELECT count(*) AS n FROM billing_ledgers
                WHERE tenant=:t AND idem=:k AND state='settled'""",
                t=app["tenant"],
                k=row["idem"].decode("ascii"),
            )
            item["settlements"] = counts["n"]
            # 审计投递状态也一并返回。
            item["audit"] = await rows(
                c,
                """SELECT eid,occurred,delivered,delivered_at FROM outbox_events
                WHERE rid=:r ORDER BY available""",
                r=rid,
            )
            return item

    # 会话历史：按企业、应用、成员和 thread 过滤，并检查关联版本仍可读。
    @api.get("/v1/threads/{thread}")
    async def history(thread: str, app: Annotated[Row, Depends(identity)]) -> list[Row]:
        async with db.pg.connect() as c:
            return await rows(
                c,
                # 审计记录里没有版本的对话直接放行；有版本的要求当前凭据可读对应库。
                """SELECT m.question,m.answer FROM messages m
                WHERE m.tenant=:t AND m.app=:a AND m.actor=:actor AND m.thread=:h
                AND EXISTS (SELECT 1 FROM audit_logs l WHERE l.rid=m.rid
                  AND (COALESCE(l.detail->>'version','0')='0' OR (:allowed AND
                   COALESCE(l.detail->>'library','manual')=ANY(
                    string_to_array(:libs,',')))))
                ORDER BY m.business_seq DESC NULLS LAST,m.created DESC LIMIT 100""",
                allowed=bool(app["can_read"]),
                libs=app["libraries"],
                t=app["tenant"],
                a=app["app"],
                h=thread,
                actor=app["actor"],
            )

    # 控制台的其他管理接口统一注册到 /lab 路由组。
    control.install(admin, db)

    # 手动触发核对：让未投递事件立即可投，并核对缺用量的待核对流水。
    @admin.post("/reconcile")
    async def sync() -> Row:
        async with db.bill.begin() as c:
            await rows(c, "UPDATE outbox_events SET available=NOW() WHERE delivered=0")
        return dict(
            checked=await billing.reconcile_pending(db),
            delivered=await billing.deliver(db),
        )

    # 控制台手册页：当前版本正文、最近版本摘要和可选试用主管。
    @admin.get("/documents/{tenant}")
    async def documents(
        tenant: control.Tenant, library: control.Library = "manual"
    ) -> Row:
        # 先取本库可用主管名单，再把企业和库名拼成内部存储用的租户键。
        people = await knowledge.reviewers(db, tenant, library)
        tenant = knowledge.scope(tenant, library)
        async with db.pg.connect() as c:
            doc = await one(c, "SELECT * FROM documents WHERE tenant=:t", t=tenant)
            # 没上传过手册时用空记录兜底，避免前端取字段报错。
            doc = doc or dict(active=0, preview=0)
            doc["reviewers"] = people
            # 当前生效版本的正文给编辑器展示，下面再附最近 20 个版本的状态。
            doc["current"] = (
                await one(
                    c,
                    "SELECT body FROM document_versions WHERE tenant=:t AND version=:v",
                    t=tenant,
                    v=doc["active"],
                )
            ).get("body", "")
            doc["versions"] = await rows(
                c,
                """SELECT version,status,progress,error,encoder,deliveries,
                left(body,120) AS summary FROM document_versions
                WHERE tenant=:t ORDER BY version DESC LIMIT 20""",
                t=tenant,
            )
            return doc

    # 用内置 20 题评测某个版本，可选再对比基线版本；仅 mock 的内置企业可用。
    @admin.get("/quality/{tenant}")
    async def compare(
        tenant: control.Tenant, version: int, baseline: int | None = None
    ) -> Row:
        if profiles.live() or tenant not in corpus.BOOKS:
            raise HTTPException(404, "仅内置模拟企业提供评测数据")
        return dict(
            current=await knowledge.evaluate(db, tenant, version),
            baseline=await knowledge.evaluate(db, tenant, baseline)
            if baseline and baseline != version
            else None,
        )

    @admin.post("/documents/{tenant}")
    async def upload(
        tenant: control.Tenant, body: Upload, library: control.Library = "manual"
    ) -> Row:
        # 故障注入只在 mock 模式可用。
        if profiles.live() and body.fault:
            raise HTTPException(422, "实验故障只用于 mock")
        tenant = knowledge.scope(tenant, library)
        version = await knowledge.upload(db, tenant, body.text, body.fault)
        await jobs.dispatch(db, version)
        return {"version": version}

    # 对单个版本执行操作：preview 试用、publish 发布、replay 重放、withdraw 撤回。
    @admin.post("/documents/{tenant}/{version}/{action}")
    async def edit(
        tenant: control.Tenant,
        version: int,
        action: Literal["preview", "publish", "replay", "withdraw"],
        body: Audience | None = None,
        library: control.Library = "manual",
    ) -> Row:
        readers = body.readers if body else []
        # 试用名单必须非空且都是本库有权限的主管，名单以服务端记录为准。
        if action == "preview":
            allowed = {p["id"] for p in await knowledge.reviewers(db, tenant, library)}
            if not readers or not set(readers) <= allowed:
                raise HTTPException(422, "请指定有权读取该库的试用主管")
        # 企业和库名拼成内部存储用的租户键。
        tenant = knowledge.scope(tenant, library)
        if action == "withdraw":
            async with db.pg.begin() as c:
                # 只有当前试用版本确实是它时才撤回，避免误撤后来发布的试用版。
                changed = await one(
                    c,
                    """UPDATE documents SET preview=0,readers=NULL
                  WHERE tenant=:t AND preview=:v AND preview>0 RETURNING tenant""",
                    t=tenant,
                    v=version,
                )
                if not changed:
                    raise HTTPException(409, "试用版本已变更")
        # 重放只针对失败版本：清掉故障标记和进度后重新派发。
        elif action == "replay":
            async with db.pg.begin() as c:
                doc = await one(
                    c,
                    """UPDATE document_versions SET fault=false,
                    status='building',progress=0,error='',retry_at=now() WHERE tenant=:t
                    AND version=:v AND status='failed' RETURNING version""",
                    v=version,
                    t=tenant,
                )
                if not doc:
                    raise HTTPException(409, "仅能重放失败的版本")
            await jobs.dispatch(db, version)
        # 发布或试用交给 knowledge.publish，试用时把名单一起写入。
        else:
            await knowledge.publish(db, tenant, version, action == "preview", readers)
        return {"version": version}

    # 先订阅再取持久状态。即使消息丢失，超时后也会重新读取数据库。
    # 实时进度接口：先订阅 Redis 再读库，每 3 秒重读一次，直到不再 building。
    @admin.get("/progress/{version}")
    async def progress(version: int) -> StreamingResponse:
        async def snapshots() -> AsyncGenerator[str]:
            async with db.cache.pubsub() as sub:  # pyright: ignore[reportUnknownMemberType]
                # 先订阅这个版本的频道，避免订阅前刚开始的任务更新丢失。
                await sub.subscribe(f"progress:{version}")  # pyright: ignore[reportUnknownMemberType]
                # 每轮都从数据库读最新进度推给浏览器，通知丢了也能靠超时补上。
                while True:
                    async with db.pg.connect() as c:
                        row = await one(
                            c,
                            """SELECT progress,status FROM
                            document_versions WHERE version=:v""",
                            v=version,
                        )
                    yield event(row)
                    # 状态不是 building 就结束推送。
                    if row.get("status") != "building":
                        return
                    # 有更新通知就立刻进入下一轮，没有则最多等 3 秒。
                    await sub.get_message(ignore_subscribe_messages=True, timeout=3)

        return StreamingResponse(snapshots(), media_type="text/event-stream")

    api.include_router(admin)
    return api
