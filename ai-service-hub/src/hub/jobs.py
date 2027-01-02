"""本地 Worker 用独立进程。消息只携带版本号，不把整份文档放入 Redis。"""

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any, cast

import httpx
import structlog
from celery import Celery
from fastapi import HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError

from hub.billing import deliver, reconcile_pending
from hub.db import HOST, Stores, one, rows, stores
from hub.knowledge import ingest, push

# Broker 用 Redis 的 1 号库，结果后端用 2 号库；下面按任务类型拆队列。
worker = Celery("hub", broker=HOST + "/1", backend=HOST + "/2")
worker.conf.update(
    # 一次只预取一个任务，慢文档不会全部堆在某个 Worker 本地。
    worker_prefetch_multiplier=1,
    # 执行完才确认，Worker 中途崩溃会重新投递；结果不落库。
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_ignore_result=True,
    broker_transport_options={"visibility_timeout": 3600},
    # 每类任务走同名队列，Worker 可按队列单独扩容或排查。
    task_routes={
        name: {"queue": name}
        for name in ["doc_ingest", "outbox_sync", "reconcile", "dlq"]
    },
    # Beat 定时：每 10 秒补发文档任务，每 5 秒投递审计，每 60 秒核对回执。
    beat_schedule={
        "retry-docs": {
            "task": "dispatch_docs",
            "schedule": 10.0,
            "options": {"queue": "doc_ingest"},
        },
        "deliver": {"task": "outbox_sync", "schedule": 5.0},
        "check": {"task": "reconcile", "schedule": 60.0},
    },
)


# worker 子进程只在任务执行时创建自己的事件循环和连接池。
async def run(job: Callable[[Stores], Coroutine[Any, Any, object]]) -> None:
    async with stores() as db:
        await job(db)
        # 成功跑完投递或派发后写存活标记，看板据此判断对应任务在运行。
        if job is deliver or job is dispatch:
            name = "worker" if job is deliver else "scheduler"
            await db.cache.set("jobs:" + name, "1", ex=40)


# 投递账务事件到 PostgreSQL 审计库。
@worker.task(name="outbox_sync")
def sync_audits() -> None:
    asyncio.run(run(deliver))


# 定时核对缺少用量的待核对流水，同时恢复超期的 processing 流水。
@worker.task(name="reconcile")
def check_receipts() -> None:
    asyncio.run(run(reconcile_pending))


# 失败归档与状态变更同一事务，晚到的死信不覆盖已成功或已修复的重放。
async def archive(db: Stores, version: int, delivery: int = 0) -> None:
    # 只接受仍在 building、无人领取且投递次数对得上的版本，防晚到的死信覆盖结果。
    async with db.pg.begin() as c:
        data = await one(
            c,
            """UPDATE document_versions SET status='failed',
            error='向量化失败，已进入死信队列'
            WHERE version=:v AND status='building'
            AND (:n=0 OR deliveries=:n) AND owner IS NULL RETURNING version""",
            v=version,
            n=delivery,
        )
        if data:
            # 唯一约束防重复记录；版本状态改成 failed 后页面能看到原因。
            await rows(
                c,
                """INSERT INTO dead_letter_tasks(version,reason)
                VALUES(:v,'向量化失败') ON CONFLICT DO NOTHING""",
                v=version,
            )
    # 事务提交后再推送页面进度，推送失败不影响失败状态已落库。
    if data:
        await push(db, version, -1)


# 死信队列任务：把重试耗尽的版本标记为失败。
@worker.task(name="dlq")
def dead(version: int, delivery: int = 0) -> None:
    asyncio.run(run(lambda db: archive(db, version, delivery)))


# 文档切片与向量化任务；失败按 1、2 秒退避重试两次，仍失败进死信队列。
@worker.task(name="doc_ingest")
def build(version: int, retry: int = 0, delivery: int = 0) -> None:
    try:
        asyncio.run(run(lambda db: ingest(db, version, delivery=delivery)))
    # 业务校验、Redis、上游 HTTP 和 FastAPI 抛出的错误都算可重试失败。
    except (ValueError, RedisError, httpx.HTTPError, HTTPException):
        if retry < 2:
            build.apply_async(args=(version, retry + 1, delivery), countdown=2**retry)
        else:
            dead.delay(version, delivery)


# 原子领取有期限的派发权，发布失败或 Worker 崩溃后允许再次派发。
async def dispatch(db: Stores, version: int = 0) -> int:
    # 原子领取到期的 building 版本：投递次数加一并把重试时间推后 90 秒；
    # SKIP LOCKED 允许多个调度者同时领取不同版本。
    async with db.pg.begin() as c:
        pending = await rows(
            c,
            """UPDATE document_versions SET deliveries=deliveries+1,
            retry_at=now()+interval '90 seconds'
            WHERE version IN (SELECT version FROM document_versions
              WHERE status='building' AND retry_at<=now()
              AND (lease_until IS NULL OR lease_until<=now())
              AND (:v=0 OR version=:v) ORDER BY retry_at
              LIMIT 20 FOR UPDATE SKIP LOCKED)
            RETURNING version,deliveries""",
            v=version,
        )
    for doc in pending:
        try:
            # 投递消息放到线程里，避免阻塞当前事件循环。
            await asyncio.to_thread(
                build.apply_async,
                args=(doc["version"], 0, doc["deliveries"]),
                retry=False,
            )
        except Exception:
            # 发布结果不明。即使实际已送达，切片事务也会检查版本状态。
            structlog.get_logger().warning("dispatch_deferred", version=doc["version"])
            # 投递异常时把 retry_at 拨回现在，下一轮定时任务会再次派发。
            async with db.pg.begin() as c:
                await rows(
                    c,
                    """UPDATE document_versions SET retry_at=now()
                    WHERE version=:v AND status='building'""",
                    v=doc["version"],
                )
    return len(pending)


# 定时兜底：把到期的 building 版本重新派给 Worker。
@worker.task(name="dispatch_docs")
def rescue_documents() -> None:
    asyncio.run(run(dispatch))


async def queues() -> dict[str, int]:
    # Broker 独占 1 号库。这里统计等待领取的消息，不含运行中的任务。
    broker = Redis.from_url(HOST + "/1", socket_timeout=2)  # pyright: ignore[reportUnknownMemberType]
    async with broker:
        # 返回四个队列里等待领取的消息数，不含正在执行的任务。
        keys = ["doc_ingest", "outbox_sync", "reconcile", "dlq"]
        execute = cast(Any, broker.execute_command)  # pyright: ignore[reportUnknownMemberType]
        return {name: int(await execute("LLEN", name)) for name in keys}
