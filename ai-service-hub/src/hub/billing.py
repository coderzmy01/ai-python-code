"""MySQL 决定是否扣款。向 PostgreSQL 重放事件不会再次修改余额。"""

import json
import os
from datetime import UTC
from typing import Any

from fastapi import HTTPException

from hub import runs
from hub.db import Row, Stores, digest, encode, one, rows


# 密钥只用于反查，不把值放入任何追踪记录。
# 应用密钥定位企业和应用，成员密钥再收窄资料库权限；校验不通过返回 401 或 403。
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
            # 密钥绑定运行模式：mock 模式的密钥不能用在 real 部署上。
            if bool(app["live"]) != (os.getenv("LLM_MODE", "mock") == "real"):
                raise HTTPException(403, "应用与当前运行模式不匹配")
            app.update(actor="", role="app")
            # 要求成员凭据的应用，调用方必须再带 X-Member-Key。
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
                # 成员必须属于同一企业；资料库权限取应用和成员的公共部分。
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
    # detail 里存着请求快照，再把三列账务状态合并进去返回给调用方。
    item: Row = json.loads(row["detail"])
    item.update(state=row["state"], cost=row["cost"], reserved=row["reserved"])
    return item


# 处理已存在的业务键：内容或应用不一致 409；处理中 409 并带回编号；完成后回放。
def previous(row: Row, fingerprint: str) -> Row:
    if row["fingerprint"] != fingerprint:
        raise HTTPException(409, "同一个业务键已绑定其他内容或应用")
    if row["state"] == "processing":
        raise HTTPException(
            409, "该操作正在处理", headers={"X-Operation-ID": row["rid"]}
        )
    return unpack(row)


FIND = "SELECT * FROM billing_ledgers WHERE tenant=:t AND idem=:k"


# 按企业和幂等键查已有业务，有记录就走重放规则，没有返回空字典。
async def lookup(db: Stores, tenant: str, key: str, fingerprint: str) -> Row:
    async with db.bill.connect() as c:
        row = await one(c, FIND, t=tenant, k=key)
    return previous(row, fingerprint) if row else {}


# 幂等复核、冻结、创建流水在一个短事务中完成。此时尚未请求模型。
async def reserve(
    db: Stores, item: Row, key: str, fingerprint: str, amount: int
) -> Row:
    tenant = item["tenant"]
    # 先锁企业账户行，同一企业的扣款和预留在这里串行。
    async with db.bill.begin() as c:
        wallet = await one(
            c,
            """SELECT balance,month_limit,service_floor FROM quota_accounts
            WHERE tenant=:t FOR UPDATE""",
            t=tenant,
        )
        # 锁内再查一次幂等键，并发重发只有第一个能继续往下预留。
        found = await one(c, FIND + " FOR UPDATE", t=tenant, k=key)
        if found:
            return previous(found, fingerprint)
        # 共享账户锁内同时检查本应用的预算，计入仍被占用的预留。
        policy = await one(
            c,
            "SELECT budget,priority FROM api_keys WHERE app=:a FOR UPDATE",
            a=item["app"],
        )
        # 属于某个任务的调用还要过任务级积分、Token 和次数检查。
        if item.get("run_id"):
            await runs.check(c, item, amount)
        # 优先应用不受保底线限制，普通应用扣完不能低于保底余额。
        floor = 0 if policy["priority"] else wallet["service_floor"]
        # 月度预算按 UTC 自然月累计：未结的占预留额，已结束的占实际费用。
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
        # 扣掉本次预留后不能跌破保底线；保底为 0 时这条不生效。
        if amount and wallet["balance"] - amount < floor and floor:
            raise HTTPException(402, "剩余额度已为优先应用保留")
        # 应用自己的预算也累计处理中和待核对的预留。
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
        # 余额不够就到此为止，不写流水也不请求模型。
        if wallet["balance"] < amount:
            raise HTTPException(402, "可用额度不足，未请求模型")
        # 可用余额转成冻结额，两列在同一事务里修改。
        await rows(
            c,
            """UPDATE quota_accounts SET balance=balance-:n,held=held+:n
            WHERE tenant=:t""",
            n=amount,
            t=tenant,
        )
        # 写一条 processing 流水：预留额度、5 分钟处理期限，detail 存请求快照。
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
    # 先锁企业账户再锁流水，和 reserve 保持同样的加锁顺序。
    async with db.bill.begin() as c:
        await one(
            c, "SELECT tenant FROM quota_accounts WHERE tenant=:t FOR UPDATE", t=tenant
        )
        current = await one(
            c, "SELECT * FROM billing_ledgers WHERE rid=:r FOR UPDATE", r=rid
        )
        # 只有期望状态才收尾；重复回执进来时状态已变，直接返回避免二次解冻。
        if current["state"] != ("pending_reconcile" if reconcile else "processing"):
            return
        if recovery:
            # 加锁重读，不能用扫描时的旧快照解冻已发出的请求。
            # 按 dispatch 判断是否真发出去过：没发出去的才能全额释放。
            item = unpack(current)
            item.update(
                sent=current["dispatch"] != "reserved", end_reason="interrupted"
            )
        tokens = item.get("tokens")
        amount = current["reserved"]
        charge = 0
        if item["cache_hit"]:
            # 缓存命中没有调用模型，不扣费。
            state = "free"
        elif not item["sent"]:
            # 没向上游发出去过，全额释放预留。
            state = "released"
        elif manual:
            # 人工核对：按确认积分结算，范围 0 到冻结额，并留下调整记录。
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
        # 缺用量，或按单价算出来超过冻结额，都不能自动结算，转待核对。
        elif tokens is None or item.get("charge", tokens * item["rate"]) > amount:
            state = "pending_reconcile"
        else:
            charge = item.get("charge", tokens * item["rate"])
            state = "settled"
        # 对账时依旧缺用量，保持待核对，不动预留额。
        if state == "pending_reconcile" and reconcile:
            return
        # 除继续待核对的，都解冻预留：实际费用从余额扣，差额退回。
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
        # 同事务写 outbox 事件；事件号带状态，保证同一状态只产生一次。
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
    # 只取到时间的未投递事件，按可用时间顺序一次最多 100 条。
    async with db.bill.connect() as c:
        batch = await rows(
            c,
            """SELECT o.*,l.seq,l.created AS business_time FROM outbox_events o
            JOIN billing_ledgers l USING(rid)
            WHERE delivered=0 AND available<=NOW() ORDER BY available LIMIT 100""",
        )
    for task in batch:
        item: dict[str, Any] = json.loads(task["body"])
        # 审计库以事件号为唯一键，重投时 ON CONFLICT DO NOTHING 不会重复写。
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
            # 只有带 thread 且正常完成的回答才进入聊天历史，顺序沿用流水 seq。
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
        # PostgreSQL 写成功后才标记已投递；中途退出下次重投仍安全。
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
    # 先把超期未收尾的流水按中断处理，再核对有回执的待核对记录。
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
            # 本地模拟按约定价格重算积分：前 12 个 Token 算输入，其余算输出。
            # 仅本地供应商使用这份回执表，约定前 12 个为输入。
            from hub.routing import apply_usage

            apply_usage(item, min(row["tokens"], 12), max(row["tokens"] - 12, 0))
        # 真实用量以回执为准，标记来源后按正常流程结算。
        item.update(tokens=row["tokens"], usage_source="receipt")
        await settle(db, item, reconcile=True)
    return len(pending)


# 先持久化可能已发出，再开始网络 I/O。超期操作被恢复任务接管后不能迟发。
async def mark_sent(db: Stores, item: Row) -> None:
    # 属于任务的调用先确认任务还在运行，已取消或结束的不再发出。
    async with db.bill.begin() as c:
        if (
            item.get("run_id")
            and (await runs.owned(c, item["run_id"], item, True))["status"] != "running"
        ):
            item["sent"] = False
            item["attempts"][-1]["result"] = "任务已停止，未发送"
            raise HTTPException(409, "任务已停止")
        # 锁流水并确认仍是 processing 且未过期；超期的交给恢复任务处理。
        current = await one(
            c,
            """SELECT state FROM billing_ledgers WHERE rid=:r
            AND deadline>UTC_TIMESTAMP() FOR UPDATE""",
            r=item["rid"],
        )
        if current.get("state") != "processing":
            raise HTTPException(409, "操作已过期")
        # 先把「已开始发送」落库，再开始网络请求，崩溃后才知道不能直接释放。
        await rows(
            c,
            """UPDATE billing_ledgers SET dispatch='started',detail=:j
            WHERE rid=:r""",
            r=item["rid"],
            j=encode(item),
        )


# 超过总请求期限后重查账本。发出过的操作只能依靠回执或人工凭证核对。
async def recover(db: Stores) -> int:
    # 找出 processing 且处理期限已过的流水，逐笔按恢复模式收尾。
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
