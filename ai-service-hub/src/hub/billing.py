"""MySQL 决定是否扣款。向 PostgreSQL 重放事件不会再次修改余额。"""

import json
import os
from datetime import UTC
from typing import Any

from fastapi import HTTPException

from hub import runs
from hub.db import Row, Stores, digest, encode, one, rows


# 密钥只用于反查，不把值放入任何追踪记录。
async def identify(db: Stores, bearer: str, member: str = "") -> Row:
    if bearer.startswith("Bearer "):
        async with db.bill.connect() as c:
            app = await one(
                c,
                """SELECT k.app,k.title,k.tenant,k.can_read,k.rpm,k.tpm,k.routes,
                k.require_member,k.libraries,k.live,
                q.rpm AS team_rpm,q.tpm AS team_tpm FROM api_keys k
                JOIN quota_accounts q USING(tenant) WHERE digest=:d
                AND k.enabled AND (expires IS NULL OR expires>UTC_TIMESTAMP())""",
                d=digest(bearer[7:]),
            )
        if app:
            if bool(app["live"]) != (os.getenv("LLM_MODE", "mock") == "real"):
                raise HTTPException(403, "应用与当前运行模式不匹配")
            app.update(actor="", role="app")
            if app["require_member"] and not member:
                raise HTTPException(403, "请提供成员凭据")
            if member:
                async with db.bill.connect() as c:
                    who = await one(
                        c,
                        """SELECT id,role,libraries FROM members
                        WHERE digest=:d AND tenant=:t AND enabled""",
                        d=digest(member),
                        t=app["tenant"],
                    )
                if not who:
                    raise HTTPException(403, "成员凭据无效")
                allowed = set(app["libraries"].split(",")) & set(
                    who["libraries"].split(",")
                )
                app.update(
                    actor=who["id"],
                    role=who["role"],
                    libraries=",".join(sorted(allowed)),
                )
            return app
    raise HTTPException(401, "请检查应用密钥")


# 同键换应用也要拒绝，尤其不能回放本企业其他应用的回答。
def unpack(row: Row) -> Row:
    item: Row = json.loads(row["detail"])
    item.update(state=row["state"], cost=row["cost"], reserved=row["reserved"])
    return item


def previous(row: Row, fingerprint: str) -> Row:
    if row["fingerprint"] != fingerprint:
        raise HTTPException(409, "同一个业务键已绑定其他内容或应用")
    if row["state"] == "processing":
        raise HTTPException(
            409, "该操作正在处理", headers={"X-Operation-ID": row["rid"]}
        )
    return unpack(row)


FIND = "SELECT * FROM billing_ledgers WHERE tenant=:t AND idem=:k"


async def lookup(db: Stores, tenant: str, key: str, fingerprint: str) -> Row:
    async with db.bill.connect() as c:
        row = await one(c, FIND, t=tenant, k=key)
    return previous(row, fingerprint) if row else {}


# 幂等复核、冻结、创建流水在一个短事务中完成。此时尚未请求模型。
async def reserve(
    db: Stores, item: Row, key: str, fingerprint: str, amount: int
) -> Row:
    tenant = item["tenant"]
    async with db.bill.begin() as c:
        wallet = await one(
            c,
            """SELECT balance,month_limit,service_floor FROM quota_accounts
            WHERE tenant=:t FOR UPDATE""",
            t=tenant,
        )
        found = await one(c, FIND + " FOR UPDATE", t=tenant, k=key)
        if found:
            return previous(found, fingerprint)
        # 共享账户锁内同时检查本应用的预算，计入仍被占用的预留。
        policy = await one(
            c,
            "SELECT budget,priority FROM api_keys WHERE app=:a FOR UPDATE",
            a=item["app"],
        )
        if item.get("run_id"):
            await runs.check(c, item, amount)
        floor = 0 if policy["priority"] else wallet["service_floor"]
        if wallet["month_limit"] is not None and amount:
            month = await one(
                c,
                """SELECT COALESCE(SUM(CASE WHEN state IN
              ('processing','pending_reconcile') THEN reserved ELSE cost END),0) AS n
              FROM billing_ledgers WHERE tenant=:t AND created>=
              DATE_FORMAT(UTC_TIMESTAMP(),'%Y-%m-01')""",
                t=tenant,
            )
            if month["n"] + amount + floor > wallet["month_limit"]:
                raise HTTPException(402, "企业本月可用预算不足")
        if amount and wallet["balance"] - amount < floor and floor:
            raise HTTPException(402, "剩余额度已为优先应用保留")
        if policy["budget"] is not None:
            used = await one(
                c,
                """SELECT COALESCE(SUM(CASE WHEN state IN
                ('pending_reconcile','processing') THEN reserved ELSE cost END),0)
                AS total FROM billing_ledgers WHERE app=:a""",
                a=item["app"],
            )
            if used["total"] + amount > policy["budget"]:
                raise HTTPException(402, "应用预算不足")
        if wallet["balance"] < amount:
            raise HTTPException(402, "可用额度不足，未请求模型")
        await rows(
            c,
            """UPDATE quota_accounts SET balance=balance-:n,held=held+:n
            WHERE tenant=:t""",
            n=amount,
            t=tenant,
        )
        await rows(
            c,
            """INSERT INTO billing_ledgers
            (rid,app,tenant,idem,fingerprint,state,reserved,detail,dispatch,deadline,run_id)
            VALUES (:r,:a,:t,:k,:f,'processing',:n,:j,'reserved',
                DATE_ADD(UTC_TIMESTAMP(), INTERVAL 5 MINUTE),:run)""",
            run=item.get("run_id"),
            r=item["rid"],
            a=item["app"],
            t=tenant,
            k=key,
            f=fingerprint,
            n=amount,
            j=encode(item),
        )
    return {}


# 按账务状态收尾。同一回执即使发了两次，也只能解冻一次。
async def settle(
    db: Stores,
    item: Row,
    *,
    reconcile: bool = False,
    recovery: bool = False,
    manual: str = "",
) -> None:
    rid, tenant = item["rid"], item["tenant"]
    async with db.bill.begin() as c:
        await one(
            c, "SELECT tenant FROM quota_accounts WHERE tenant=:t FOR UPDATE", t=tenant
        )
        current = await one(
            c, "SELECT * FROM billing_ledgers WHERE rid=:r FOR UPDATE", r=rid
        )
        if current["state"] != ("pending_reconcile" if reconcile else "processing"):
            return
        if recovery:
            # 加锁重读，不能用扫描时的旧快照解冻已发出的请求。
            item = unpack(current)
            item.update(
                sent=current["dispatch"] != "reserved", end_reason="interrupted"
            )
        tokens = item.get("tokens")
        amount = current["reserved"]
        charge = 0
        if item["cache_hit"]:
            state = "free"
        elif not item["sent"]:
            state = "released"
        elif manual:
            charge = item["confirmed"]
            if not 0 <= charge <= amount:
                raise HTTPException(422, "人工核对不能超出冻结额度")
            state = "settled" if charge else "released"
            await rows(
                c,
                """INSERT INTO adjustments(rid,note,amount,operator_id)
                       VALUES(:r,:note,:cost,'platform')""",
                r=rid,
                note=manual,
                cost=charge,
            )
        elif tokens is None or item.get("charge", tokens * item["rate"]) > amount:
            state = "pending_reconcile"
        else:
            charge = item.get("charge", tokens * item["rate"])
            state = "settled"
        if state == "pending_reconcile" and reconcile:
            return
        if state != "pending_reconcile":
            await rows(
                c,
                """UPDATE quota_accounts SET held=held-:n,
                balance=balance+:n-:cost WHERE tenant=:t""",
                n=amount,
                cost=charge,
                t=tenant,
            )
        item.update(state=state, cost=charge, reserved=amount)
        await rows(
            c,
            """UPDATE billing_ledgers SET state=:s,cost=:cost,detail=:j
            WHERE rid=:r""",
            s=state,
            cost=charge,
            j=encode(item),
            r=rid,
        )
        # 模拟审计端暂停接收。账务提交不依赖 PG 是否可用。
        delay = 120 if item.get("fault") == "audit" else 0
        await rows(
            c,
            """INSERT INTO outbox_events(eid,rid,body,available,occurred)
            VALUES(:e,:r,:j,TIMESTAMPADD(SECOND,:d,NOW()),UTC_TIMESTAMP(6))""",
            e=rid + "-" + state,
            r=rid,
            j=encode(item),
            d=delay,
        )


# PG 提交后进程退出，下一轮仍可能拿到同一事件。唯一键负责去重。
async def deliver(db: Stores) -> int:
    async with db.bill.connect() as c:
        batch = await rows(
            c,
            """SELECT o.*,l.seq,l.created AS business_time FROM outbox_events o
            JOIN billing_ledgers l USING(rid)
            WHERE delivered=0 AND available<=NOW() ORDER BY available LIMIT 100""",
        )
    for task in batch:
        item: dict[str, Any] = json.loads(task["body"])
        async with db.pg.begin() as c:
            await rows(
                c,
                """INSERT INTO audit_logs VALUES(:e,:t,:a,:r,CAST(:j AS jsonb))
                ON CONFLICT DO NOTHING""",
                e=task["eid"],
                r=task["rid"],
                t=item["tenant"],
                a=item["app"],
                j=task["body"],
            )
            if item.get("thread") and item["end_reason"] == "completed":
                await rows(
                    c,
                    """INSERT INTO messages
                    (rid,tenant,app,thread,question,answer,actor,business_seq,occurred)
                    VALUES (:r,:t,:a,:h,:q,:b,:actor,:seq,:at)
                    ON CONFLICT DO NOTHING""",
                    r=item["rid"],
                    t=item["tenant"],
                    a=item["app"],
                    h=item["thread"],
                    q=item["question"],
                    b=item["answer"],
                    actor=item.get("actor", ""),
                    seq=task["seq"],
                    at=task["business_time"].replace(tzinfo=UTC),
                )
        async with db.bill.begin() as c:
            await rows(
                c,
                """UPDATE outbox_events SET delivered=1,delivered_at=UTC_TIMESTAMP(6)
                WHERE eid=:e AND delivered=0""",
                e=task["eid"],
            )
    return len(batch)


# 只认能通过请求号核实的供应商回执，缺失时继续等待。
async def reconcile_pending(db: Stores) -> int:
    await recover(db)
    async with db.bill.connect() as c:
        pending = await rows(
            c,
            """SELECT l.*,p.tokens FROM billing_ledgers l
            JOIN provider_receipts p USING(rid)
            WHERE l.state='pending_reconcile' LIMIT 100""",
        )
    for row in pending:
        item = unpack(row)
        if "price" in item:
            # 仅本地供应商使用这份回执表，约定前 12 个为输入。
            from hub.routing import apply_usage

            apply_usage(item, min(row["tokens"], 12), max(row["tokens"] - 12, 0))
        item.update(tokens=row["tokens"], usage_source="receipt")
        await settle(db, item, reconcile=True)
    return len(pending)


# 先持久化可能已发出，再开始网络 I/O。超期操作被恢复任务接管后不能迟发。
async def mark_sent(db: Stores, item: Row) -> None:
    async with db.bill.begin() as c:
        if (
            item.get("run_id")
            and (await runs.owned(c, item["run_id"], item, True))["status"] != "running"
        ):
            item["sent"] = False
            item["attempts"][-1]["result"] = "任务已停止，未发送"
            raise HTTPException(409, "任务已停止")
        current = await one(
            c,
            """SELECT state FROM billing_ledgers WHERE rid=:r
            AND deadline>UTC_TIMESTAMP() FOR UPDATE""",
            r=item["rid"],
        )
        if current.get("state") != "processing":
            raise HTTPException(409, "操作已过期")
        await rows(
            c,
            """UPDATE billing_ledgers SET dispatch='started',detail=:j
            WHERE rid=:r""",
            r=item["rid"],
            j=encode(item),
        )


# 超过总请求期限后重查账本。发出过的操作只能依靠回执或人工凭证核对。
async def recover(db: Stores) -> int:
    async with db.bill.connect() as c:
        batch = await rows(
            c,
            """SELECT rid,tenant FROM billing_ledgers
            WHERE state='processing' AND (deadline IS NULL OR deadline<=UTC_TIMESTAMP())
            LIMIT 100""",
        )
    for record in batch:
        await settle(db, record, recovery=True)
    return len(batch)
