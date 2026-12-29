"""一次业务操作经过哪些判断，用相同的请求编号串联起来。"""

import asyncio
import re
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from uuid import uuid4

import anyio
import httpx
import structlog
from fastapi import HTTPException
from prometheus_client import Counter, Histogram
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from ai_hub.chat import DONE, event
from hub import billing, govern, knowledge, profiles
from hub.db import Row, Stores, digest, encode
from hub.routing import MAX_TOKENS, Chat, Incomplete, Router

FINISH = Counter("hub_requests", "已收尾的业务操作", ["reason", "state"])
STAGE = Histogram("hub_stage_seconds", "一次操作各阶段耗时", ["stage"])
FIRST = Histogram("hub_first_seconds", "收到首段非空正文耗时")
logger = structlog.get_logger()


# 只缓存单轮、无故障、主动选择复用的回答。多轮的上下文由调用方传入。
class Operation:
    def __init__(
        self, db: Stores, router: Router, app: Row, body: Chat, request_id: str = ""
    ):
        self.db, self.router, self.app, self.body = db, router, app, body
        self.start = time.monotonic()
        self.route: Row = {}
        self.rid = request_id or uuid4().hex
        self.replay = False
        self.key = ""
        self.item: Row = dict(
            rid=self.rid,
            tenant=app["tenant"],
            app=app["app"],
            model=body.model,
            actor=app.get("actor", ""),
            stages={"身份验证": app.get("auth_ms", 0)},
            library=body.library,
            attempts=[],
            answer="",
            sent=False,
            tokens=None,
            cache_hit=False,
            usage_source="unknown",
            rate=0,
            end_reason="client_aborted",
            fault=body.mock_fault,
            thread=body.thread,
            sources=[],
            missing=[],
            version=0,
            ttft_ms=None,
            created=int(time.time()),
        )

    # 先完成必要校验，仍能给调用方返回真实的 4xx。
    async def prepare(self, key: str) -> None:
        body = self.body
        if body.messages[-1].role != "user":
            raise HTTPException(422, "最后一条应为用户消息")
        if any(
            re.search(r"1[3-9]\d{9}|sk-[\w-]{10,}", m.content) for m in body.messages
        ):
            raise HTTPException(422, "请先去掉手机号码或密钥")
        if not re.fullmatch(r"[!-~]{1,128}", key):
            raise HTTPException(422, "无效的业务键")
        if body.model not in self.app["routes"].split(","):
            raise HTTPException(403, "应用无权使用该模型")
        if profiles.live() and body.mock_fault != "none":
            raise HTTPException(422, "真实模式不接受实验故障")
        item = self.item
        tenant = item["tenant"]
        item["question"] = body.messages[-1].content
        if bool(body.run_id) != bool(body.step):
            raise HTTPException(422, "任务编号和步骤名须同时指定")
        if body.run_id:
            item.update(run_id=body.run_id, step=body.step)
            payload = body.model_dump()
        else:
            # 保持旧请求的幂等摘要不变。
            payload = body.model_dump(exclude={"run_id", "step"})
        fingerprint = digest(encode([self.app["app"], item["actor"], payload]))
        if body.knowledge:
            item["version"] = await knowledge.effective(self.db, self.app, body.library)
        if old := await billing.lookup(self.db, tenant, key, fingerprint):
            self.item, self.replay = old, True
            return
        self.route = await profiles.snapshot(self.db, body.model, self.router.capacity)
        if not self.route["enabled"]:
            raise HTTPException(503, "该模型已停用")
        item["route_version"] = self.route["version"]
        payload.update(
            actor=item["actor"],
            route_version=item["route_version"],
            mode="real" if profiles.live() else "mock",
        )
        item["stages"]["权限与路由"] = round((time.monotonic() - self.start) * 1000, 1)
        start = time.monotonic()
        if body.use_cache and body.mock_fault == "none" and not body.thread:
            self.key = govern.cache_key(self.app, item["version"], payload)
        limited = False
        reserved = False
        try:
            hit = await govern.acquire(self.db, self.key, self.rid) if self.key else {}
            if self.key:
                item["stages"]["等待缓存"] = round((time.monotonic() - start) * 1000, 1)
                start = time.monotonic()
            if hit:
                item.update(hit, cache_hit=True, usage_source="cache", tokens=0)
            # 真实模式保守预留输入字节、检索上下文和请求的输出上限。
            estimate = MAX_TOKENS
            if profiles.live():
                estimate = len(encode(payload).encode()) + body.max_tokens + 512
                if body.knowledge:
                    estimate += 15000
            if hit:
                estimate = 0
            rate = max(
                max(t["input_rate"], t["output_rate"]) for t in self.route["targets"]
            )
            item["estimate"] = estimate
            await govern.limit(self.db, self.app, self.rid, estimate)
            limited = True
            old = await billing.reserve(
                self.db, item, key, fingerprint, estimate * rate
            )
            item["stages"]["限流与预留"] = round((time.monotonic() - start) * 1000, 1)
            reserved = not old
            if old:
                self.item, self.replay = old, True
        finally:
            # 正常持锁到收尾。失败及同键竞争的输家现在就归还锁。
            if not reserved:
                with suppress(RedisError):
                    await govern.release(self.db, self.key, self.rid)
                    if limited:
                        await govern.adjust(self.db, self.app, self.rid, 0)

    # 结束时先落账。缓存故障不会撤销已完成的 MySQL 事务。
    async def close(self) -> None:
        item = self.item
        item["elapsed_ms"] = round((time.monotonic() - self.start) * 1000)
        await billing.settle(self.db, item)
        for stage, ms in item["stages"].items():
            STAGE.labels(stage).observe(ms / 1000)
        for attempt in item["attempts"]:
            if "first_ms" in attempt:
                STAGE.labels("模型首段").observe(attempt["first_ms"] / 1000)
        FINISH.labels(item["end_reason"], item["state"]).inc()
        logger.info(
            "request_finished",
            request_id=self.rid,
            end_reason=item["end_reason"],
            state=item["state"],
        )
        try:
            if item["tokens"] is not None or not item["sent"]:
                await govern.adjust(self.db, self.app, self.rid, item["tokens"] or 0)
            if self.key and item["end_reason"] == "completed" and not item["cache_hit"]:
                data = encode(
                    dict(
                        answer=item["answer"],
                        sources=item["sources"],
                        missing=item["missing"],
                    )
                )
                await self.db.cache.set(self.key, data, ex=300)
        except RedisError:
            logger.warning("cache_deferred", request_id=self.rid)
        finally:
            with suppress(RedisError):
                await govern.release(self.db, self.key, self.rid)

    # 流式和非流式共用生成与收尾路径。断开也要退出上游响应上下文。
    async def parts(self) -> AsyncGenerator[str]:
        item = self.item
        if self.replay:
            if item["answer"]:
                yield item["answer"]
            return
        try:
            if item["cache_hit"]:
                yield item["answer"]
            else:
                if self.body.knowledge:
                    started = time.monotonic()
                    result = await knowledge.inspect(
                        self.db,
                        knowledge.scope(item["tenant"], item["library"]),
                        item["version"],
                        item["question"],
                    )
                    item.update(sources=result["data"], missing=result["missing"])
                    item["stages"]["授权检索"] = round(
                        (time.monotonic() - started) * 1000, 1
                    )
                timer = asyncio.timeout(self.route["timeout"])
                async with (
                    timer,
                    aclosing(
                        self.router.generate(
                            self.db, self.body, item, self.route, timer
                        )
                    ) as pieces,
                ):
                    async for piece in pieces:
                        if not item["answer"]:
                            elapsed = time.monotonic() - self.start
                            FIRST.observe(elapsed)
                            item["ttft_ms"] = round(elapsed * 1000)
                        item["answer"] += piece
                        yield piece
            item["end_reason"] = "completed"
        except TimeoutError:
            item["end_reason"] = item.get("timeout_stage", "queue_timeout")
        except Incomplete:
            item["end_reason"] = item.get("timeout_stage", "upstream_error")
        except (
            RedisError,
            HTTPException,
            httpx.HTTPError,
            SQLAlchemyError,
        ):
            item["end_reason"] = "upstream_error"
        finally:
            # Starlette 检测到断连时会取消读流任务。让账务收尾有机会执行。
            with anyio.CancelScope(shield=True):
                await self.close()

    # 只暴露对话协议字段。每个片段都使用同一个业务结果编号。
    def envelope(self) -> Row:
        return dict(
            id="chatcmpl-" + self.item["rid"],
            created=self.item["created"],
            model=self.body.model,
        )

    async def events(self) -> AsyncGenerator[str]:
        header = dict(self.envelope(), object="chat.completion.chunk")
        async with aclosing(self.parts()) as parts:
            async for piece in parts:
                choice = dict(index=0, delta={"content": piece}, finish_reason=None)
                yield event(dict(header, choices=[choice]))
        if self.item["end_reason"] != "completed":
            reason = self.item["end_reason"]
            yield event({"error": {"code": reason, "message": failure_message(reason)}})
            return
        yield event(
            dict(header, choices=[dict(index=0, delta={}, finish_reason="stop")])
        )
        yield DONE


def failure_message(reason: str) -> str:
    return {
        "queue_timeout": "等待模型名额超时，未发往上游",
        "connect_timeout": "连接上游超时",
        "first_timeout": "等待首段超时",
        "generation_timeout": "生成过程中超时，回答未完成",
        "client_aborted": "客户端停止接收",
    }.get(reason, "上游中断，回答未完成")
