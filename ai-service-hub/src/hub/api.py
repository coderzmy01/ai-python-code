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


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    library: str = Field(default="manual", pattern="^[a-z0-9_-]{1,32}$")
    debug: bool = False
    query: str = Field(min_length=1, max_length=512)


class Audience(BaseModel):
    readers: list[str] = Field(default_factory=list, max_length=100)


class Upload(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=40000)
    fault: bool = False


# 控制台和应用共用数据。示例域只监听本机，不把控制台当成公网管理系统。
def application(db: Stores, router: Router) -> FastAPI:
    api = FastAPI(title="AI Service Hub")
    api.add_middleware(Arrival, db=db)
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    token = os.getenv("HUB_ADMIN_TOKEN", "")
    if profiles.live() and len(token) < 24:
        raise ValueError("real 模式必须配置至少 24 字符的 HUB_ADMIN_TOKEN")
    public_demo = not token
    token = token or os.getenv("HUB_DEMO_SESSION") or secrets.token_urlsafe(24)

    @api.exception_handler(HTTPException)
    async def rejected(request: Request, exc: HTTPException) -> Response:
        if trace := getattr(request.state, "arrival", None):
            trace["reason"] = str(exc.detail)[:128]
        return await http_exception_handler(request, exc)

    @api.exception_handler(SQLAlchemyError)
    async def database_unavailable(
        request: Request, exc: SQLAlchemyError
    ) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "数据库暂不可用"})

    @api.exception_handler(RedisError)
    async def unavailable(request: Request, exc: RedisError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "限流服务暂不可用"})

    @api.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422, content={"detail": "请检查字段、类型和范围"}
        )

    async def identity(
        request: Request,
        authorization: str = Header(""),
        x_member_key: str = Header(""),
    ) -> Row:
        start = time.monotonic()
        app = await billing.identify(db, authorization, x_member_key)
        if trace := getattr(request.state, "arrival", None):
            trace.update(a=app["app"], who=app["actor"])
        app["auth_ms"] = round((time.monotonic() - start) * 1000, 1)
        return app

    async def local(request: Request, x_console: str = Header("")) -> None:
        request.state.team = ""
        if secrets.compare_digest(x_console.encode(), token.encode()):
            return
        async with db.bill.connect() as c:
            member = await one(
                c,
                """SELECT tenant FROM members WHERE digest=:d
                AND role='admin' AND enabled""",
                d=digest(x_console),
            )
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
        if request.path_params.get("tenant", member["tenant"]) != member["tenant"]:
            raise HTTPException(403, "无权管理其他企业")

    admin = APIRouter(prefix="/lab", dependencies=[Depends(local)])

    @api.get("/", include_in_schema=False)
    async def home() -> RedirectResponse:
        return RedirectResponse("/console")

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

    @admin.get("/health/incidents")
    async def cases(code: str = "", choice: int | None = None) -> Row:
        path = ROOT / "samples" / "incidents-mock.json"
        if profiles.live() or not path.is_file():
            return {}
        info: Row = json.loads(path.read_text(encoding="utf8"))
        for case in info["cases"]:
            if case["code"] == code and choice is not None:
                return dict(
                    correct=case["answer"] == choice,
                    reason=case["reason"] if case["answer"] == choice else "",
                )
            case.pop("reason")
            case.pop("answer")
        return info

    @admin.get("/health/mix")
    async def spread() -> Row:
        path = ROOT / "samples" / "mix-mock.json"
        if profiles.live() or not path.is_file():
            return {}
        result: Row = json.loads(path.read_text(encoding="utf8"))
        for group in result["groups"]:
            group.pop("records", None)
        return result

    @admin.get("/health/comparison")
    async def comparison() -> Row:
        path = ROOT / "samples" / "comparison-mock.json"
        if not profiles.live() and path.is_file():
            result: Row = json.loads(path.read_text(encoding="utf-8"))
            for group in result["groups"]:
                group.pop("records", None)
            return result
        return {}

    @admin.get("/health/drills")
    async def report() -> Row:
        path = ROOT / "samples" / "drills-mock.json"
        if not profiles.live() and path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        return {}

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

    @api.get("/metrics")
    async def metrics() -> Response:
        if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
            from prometheus_client import CollectorRegistry, multiprocess

            registry = CollectorRegistry()
            multiprocess.MultiProcessCollector(registry)
            return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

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

    @api.get("/v1/runs/{rid}")
    async def task(rid: str, app: Annotated[Row, Depends(identity)]) -> Row:
        async with db.bill.connect() as c:
            return await runs.summary(c, await runs.owned(c, rid, app))

    @api.post("/v1/runs/{rid}/finish")
    async def end(
        rid: str, body: runs.Finish, app: Annotated[Row, Depends(identity)]
    ) -> Row:
        return await runs.finish(db, rid, app, body)

    @admin.get("/runs/{tenant}")
    async def timeline(tenant: control.Tenant, run_id: str = "") -> Row:
        return await runs.overview(db, tenant, run_id)

    @api.post("/v1/chat/completions")
    async def chat(
        request: Request,
        body: Chat,
        app: Annotated[Row, Depends(identity)],
        idempotency_key: str | None = Header(None),
    ) -> Response:
        inbound = request.state.arrival
        op = Operation(db, router, app, body, inbound["q"])
        await op.prepare(op.rid if idempotency_key is None else idempotency_key)
        inbound["outcome"] = "replay" if op.replay else "accepted"
        headers = {
            "X-Request-ID": op.rid,
            "X-Operation-ID": op.item["rid"],
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        }
        if body.stream:
            return StreamingResponse(
                op.events(), media_type="text/event-stream", headers=headers
            )
        async for _ in op.parts():
            pass
        if op.item["end_reason"] != "completed":
            reason = op.item["end_reason"]
            return JSONResponse(
                {"error": {"code": reason, "message": failure_message(reason)}},
                504 if reason.endswith("_timeout") else 502,
                headers,
            )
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
            if item.get("actor", "") != app["actor"]:
                raise HTTPException(404, "无此记录")
            if item.get("version"):
                await knowledge.effective(db, app, item.get("library", "manual"))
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
            item["audit"] = await rows(
                c,
                """SELECT eid,occurred,delivered,delivered_at FROM outbox_events
                WHERE rid=:r ORDER BY available""",
                r=rid,
            )
            return item

    @api.get("/v1/threads/{thread}")
    async def history(thread: str, app: Annotated[Row, Depends(identity)]) -> list[Row]:
        async with db.pg.connect() as c:
            return await rows(
                c,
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

    control.install(admin, db)

    @admin.post("/reconcile")
    async def sync() -> Row:
        async with db.bill.begin() as c:
            await rows(c, "UPDATE outbox_events SET available=NOW() WHERE delivered=0")
        return dict(
            checked=await billing.reconcile_pending(db),
            delivered=await billing.deliver(db),
        )

    @admin.get("/documents/{tenant}")
    async def documents(
        tenant: control.Tenant, library: control.Library = "manual"
    ) -> Row:
        people = await knowledge.reviewers(db, tenant, library)
        tenant = knowledge.scope(tenant, library)
        async with db.pg.connect() as c:
            doc = await one(c, "SELECT * FROM documents WHERE tenant=:t", t=tenant)
            doc = doc or dict(active=0, preview=0)
            doc["reviewers"] = people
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
        if profiles.live() and body.fault:
            raise HTTPException(422, "实验故障只用于 mock")
        tenant = knowledge.scope(tenant, library)
        version = await knowledge.upload(db, tenant, body.text, body.fault)
        await jobs.dispatch(db, version)
        return {"version": version}

    @admin.post("/documents/{tenant}/{version}/{action}")
    async def edit(
        tenant: control.Tenant,
        version: int,
        action: Literal["preview", "publish", "replay", "withdraw"],
        body: Audience | None = None,
        library: control.Library = "manual",
    ) -> Row:
        readers = body.readers if body else []
        if action == "preview":
            allowed = {p["id"] for p in await knowledge.reviewers(db, tenant, library)}
            if not readers or not set(readers) <= allowed:
                raise HTTPException(422, "请指定有权读取该库的试用主管")
        tenant = knowledge.scope(tenant, library)
        if action == "withdraw":
            async with db.pg.begin() as c:
                changed = await one(
                    c,
                    """UPDATE documents SET preview=0,readers=NULL
                  WHERE tenant=:t AND preview=:v AND preview>0 RETURNING tenant""",
                    t=tenant,
                    v=version,
                )
                if not changed:
                    raise HTTPException(409, "试用版本已变更")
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
        else:
            await knowledge.publish(db, tenant, version, action == "preview", readers)
        return {"version": version}

    # 先订阅再取持久状态。即使消息丢失，超时后也会重新读取数据库。
    @admin.get("/progress/{version}")
    async def progress(version: int) -> StreamingResponse:
        async def snapshots() -> AsyncGenerator[str]:
            async with db.cache.pubsub() as sub:  # pyright: ignore[reportUnknownMemberType]
                await sub.subscribe(f"progress:{version}")  # pyright: ignore[reportUnknownMemberType]
                while True:
                    async with db.pg.connect() as c:
                        row = await one(
                            c,
                            """SELECT progress,status FROM
                            document_versions WHERE version=:v""",
                            v=version,
                        )
                    yield event(row)
                    if row.get("status") != "building":
                        return
                    await sub.get_message(ignore_subscribe_messages=True, timeout=3)

        return StreamingResponse(snapshots(), media_type="text/event-stream")

    api.include_router(admin)
    return api
