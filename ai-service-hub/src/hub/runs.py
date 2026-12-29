"""同一任务下每笔操作独立结算。任务限额只决定能否接收下一笔。"""

import json
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncConnection

from hub.db import Row, Stores, one, rows


class Plan(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    budget: int = Field(default=512, ge=1, le=100000000)
    token_limit: int = Field(default=1024, ge=1, le=10000000)
    call_limit: int = Field(default=5, ge=1, le=50)


class Finish(BaseModel):
    status: Literal["completed", "cancelled", "failed"]
    reason: str = Field(default="", max_length=120)


async def create(db: Stores, app: Row, plan: Plan) -> Row:
    rid = uuid4().hex
    async with db.bill.begin() as c:
        await rows(
            c,
            """INSERT INTO agent_runs
          (run_id,tenant,app,actor,title,budget,token_limit,call_limit)
          VALUES(:r,:tenant,:app,:actor,:title,:budget,:token_limit,:call_limit)""",
            r=rid,
            tenant=app["tenant"],
            app=app["app"],
            actor=app["actor"],
            **plan.model_dump(),
        )
    return {"run_id": rid}


async def owned(c: AsyncConnection, rid: str, app: Row, lock: bool = False) -> Row:
    run = await one(
        c,
        """SELECT * FROM agent_runs WHERE run_id=:r AND tenant=:t
        AND app=:a AND actor=:who"""
        + (" FOR UPDATE" if lock else ""),
        r=rid,
        t=app["tenant"],
        a=app["app"],
        who=app["actor"],
    )
    if not run:
        raise HTTPException(404, "找不到当前身份的任务")
    return run


async def finish(db: Stores, rid: str, app: Row, end: Finish) -> Row:
    async with db.bill.begin() as c:
        run = await owned(c, rid, app, True)
        if run["status"] == "running":
            if end.status == "completed" and await one(
                c,
                """SELECT rid FROM billing_ledgers
              WHERE run_id=:r AND state='processing' LIMIT 1""",
                r=rid,
            ):
                raise HTTPException(409, "仍有进行中的调用")
            await rows(
                c,
                """UPDATE agent_runs SET status=:status,reason=:reason,
              finished=UTC_TIMESTAMP(6) WHERE run_id=:r""",
                r=rid,
                **end.model_dump(),
            )
        elif run["status"] != end.status:
            raise HTTPException(409, "任务已结束")
    return {"status": end.status}


async def summary(c: AsyncConnection, run: Row) -> Row:
    records = await rows(
        c,
        """SELECT rid,state,cost,reserved,detail FROM billing_ledgers
       WHERE run_id=:r ORDER BY seq""",
        r=run["run_id"],
    )
    cost = held = used = reserved = 0
    steps: list[Row] = []
    for r in records:
        item = json.loads(r["detail"])
        pending = r["state"] in ("processing", "pending_reconcile")
        cost += r["cost"]
        held += r["reserved"] if pending else 0
        used += item["tokens"] or 0
        if pending and item["tokens"] is None:
            reserved += item["estimate"]
        steps.append(
            dict(
                rid=r["rid"],
                step=item["step"],
                cost=r["cost"],
                state=r["state"],
                tokens=item["tokens"],
                ms=item.get("elapsed_ms"),
                version=item.get("version"),
                attempts=len(item["attempts"]),
            )
        )
    return dict(
        **run, cost=cost, held=held, used=used, reserved_tokens=reserved, steps=steps
    )


async def check(c: AsyncConnection, item: Row, amount: int) -> None:
    # 调用者已经锁住企业账户。仍需锁任务行，与用户的取消操作串行化。
    run = await owned(c, item["run_id"], item, True)
    if run["status"] != "running":
        raise HTTPException(409, "任务已结束")
    usage = await summary(c, run)
    if len(usage["steps"]) >= run["call_limit"]:
        raise HTTPException(429, "任务调用次数已用尽")
    if usage["cost"] + usage["held"] + amount > run["budget"]:
        raise HTTPException(402, "任务剩余积分不足以预留下一笔")
    if usage["used"] + usage["reserved_tokens"] + item["estimate"] > run["token_limit"]:
        raise HTTPException(429, "任务 Token 额度不足")


async def overview(db: Stores, tenant: str, rid: str) -> Row:
    async with db.bill.connect() as c:
        recent = await rows(
            c,
            """SELECT * FROM agent_runs WHERE tenant=:t
               ORDER BY created DESC LIMIT 20""",
            t=tenant,
        )
        selected = (
            await one(
                c,
                "SELECT * FROM agent_runs WHERE tenant=:t AND run_id=:r",
                t=tenant,
                r=rid,
            )
            if rid
            else (recent[0] if recent else {})
        )
        return dict(
            recent=recent, detail=await summary(c, selected) if selected else None
        )
