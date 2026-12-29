"""账本是统计依据。先按身份、时间与应用过滤，再聚合、分页。"""

from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query, Request

from hub import billing, profiles
from hub.db import Row, Stores, one, rows

# 时间按 UTC 统一分组，未知用量单独显示。account 分开汇总余额。
BASE = """
 SELECT l.app,l.tenant,l.rid,l.state,l.created,l.cost,l.reserved,
   l.detail->>'$.model' AS model,
   CAST(l.detail->>'$.stages."等待名额"' AS DECIMAL(10,1)) AS queued,
   CAST(l.detail->>'$.elapsed_ms' AS UNSIGNED) AS elapsed,
   l.detail->>'$.end_reason' AS reason,
   l.detail->>'$.cache_hit' AS cached,
   CAST(NULLIF(l.detail->>'$.tokens','null') AS UNSIGNED) AS tokens,
   CAST(NULLIF(l.detail->>'$.ttft_ms','null') AS UNSIGNED) AS ttft,
   CAST(l.detail->>'$.supplier_micro' AS UNSIGNED) AS procurement
 FROM billing_ledgers l JOIN api_keys k USING(app)
 WHERE k.live=:live AND (:t='' OR l.tenant=:t) AND (:a='' OR l.app=:a)
   AND l.created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())
"""
STATS = """
 count(*) AS total,COALESCE(sum(cost),0) AS cost,
 COALESCE(sum(procurement),0) AS procurement,COALESCE(sum(tokens),0) AS tokens,
 COALESCE(sum(reason='completed'),0) AS complete,
 COALESCE(sum(cached='true'),0) AS hits,
 COALESCE(sum(state='pending_reconcile'),0) AS pending,
 COALESCE(sum(state='processing'),0) AS processing,ROUND(avg(ttft)) AS first_ms
"""


def numbers(row: Row) -> Row:
    # MySQL 的 SUM / AVG 可返回 Decimal。控制台 JSON 中的计数仍应是数值。
    return {
        k: (int(v) if v == int(v) else float(v)) if isinstance(v, Decimal) else v
        for k, v in row.items()
    }


def install(admin: APIRouter, db: Stores) -> None:
    @admin.get("/overview")
    async def overview(
        request: Request,
        app: str = "",
        days: int = Query(30, ge=1, le=366),
        page: int = Query(1, ge=1, le=100000),
        before: int = Query(0, ge=0, le=2**63 - 1),
        state: str = "",
    ) -> Row:
        team = request.state.team
        mode = profiles.live()
        args = dict(t=team, a=app, days=days, live=mode)
        async with db.bill.connect() as c:
            companies = await rows(
                c,
                """SELECT * FROM quota_accounts
                WHERE :t='' OR tenant=:t ORDER BY tenant""",
                t=team,
            )
            apps = await rows(
                c,
                """SELECT k.app,k.title,k.tenant,k.can_read,
                k.rpm,k.tpm,k.enabled,k.budget,k.expires,k.routes,k.libraries,
                k.priority,k.require_member,q.title AS company,q.balance,q.held
                FROM api_keys k JOIN quota_accounts q USING(tenant)
                WHERE k.live=:l AND (:t='' OR tenant=:t)
                ORDER BY tenant,app""",
                l=mode,
                t=team,
            )
            members = await rows(
                c,
                """SELECT id,tenant,title,role,libraries,enabled
                FROM members WHERE :t='' OR tenant=:t ORDER BY tenant,title""",
                t=team,
            )
            if app and app not in {a["app"] for a in apps}:
                raise HTTPException(404, "未找到应用")
            stats = await one(c, f"SELECT {STATS} FROM ({BASE}) q", **args)
            totals = await rows(
                c,
                f"""SELECT app,{STATS} FROM ({BASE}) q
                GROUP BY app ORDER BY cost DESC""",
                **{**args, "a": ""},
            )
            unit = "%H:00" if days == 1 else "%Y-%m-%d"
            trend = await rows(
                c,
                f"""SELECT DATE_FORMAT(created,:unit) AS period,
                {STATS} FROM ({BASE}) q GROUP BY period ORDER BY period""",
                unit=unit,
                **args,
            )
            models = await rows(
                c,
                f"""SELECT model,{STATS} FROM ({BASE}) q
                GROUP BY model ORDER BY cost DESC""",
                **args,
            )
            p95 = await one(
                c,
                f"""SELECT MIN(ttft) AS p95 FROM (
                SELECT ttft,CUME_DIST() OVER(ORDER BY ttft) AS pct FROM ({BASE}) q
                WHERE ttft IS NOT NULL) w WHERE pct>=0.95""",
                **args,
            )
            records = await rows(
                c,
                """SELECT l.* FROM billing_ledgers l
                JOIN api_keys k USING(app) WHERE k.live=:live
                AND (:t='' OR l.tenant=:t) AND (:a='' OR l.app=:a)
                AND (:s='' OR l.state=:s)
                AND l.created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())
                AND (:before=0 OR l.seq<:before)
                ORDER BY l.seq DESC LIMIT 21 OFFSET :skip""",
                **args,
                s=state,
                before=before,
                skip=0 if before else (page - 1) * 20,
            )
        items: list[Row] = []
        for r in records[:20]:
            item = billing.unpack(r)
            for field in ("question", "answer", "sources"):
                item.pop(field, None)
            items.append(item)
        return dict(
            apps=apps,
            teams=companies,
            members=members,
            stats=numbers(stats | p95),
            totals=[numbers(r) for r in totals],
            trend=[numbers(r) for r in trend],
            models=[numbers(r) for r in models],
            records=items,
            more=len(records) > 20,
            next_cursor=str(records[19]["seq"]) if len(records) > 20 else "",
            team=team,
        )

    @admin.get("/record/{rid}")
    async def record(request: Request, rid: str) -> Row:
        async with db.bill.connect() as c:
            row = await one(
                c,
                """SELECT l.* FROM billing_ledgers l JOIN api_keys k USING(app)
                WHERE (l.rid=:r OR l.rid IN (SELECT rid FROM inbound
                WHERE request_id=:r)) AND k.live=:live AND (:t='' OR l.tenant=:t)""",
                r=rid,
                live=profiles.live(),
                t=request.state.team,
            )
            if not row:
                event = await one(
                    c,
                    """SELECT i.* FROM inbound i
                    LEFT JOIN api_keys k ON k.app=i.app
                    WHERE i.request_id=:r AND i.rid='' AND
                    (:t='' OR k.tenant=:t)""",
                    r=rid,
                    t=request.state.team,
                )
                if event:
                    return dict(inbound=event)
                raise HTTPException(404, "未找到业务记录")
            item = billing.unpack(row)
            rid = row["rid"]
            item["requests"] = await rows(
                c,
                """SELECT request_id,outcome,status,reason,created
                FROM inbound WHERE rid=:r ORDER BY created LIMIT 100""",
                r=rid,
            )
            item["audit"] = await rows(
                c,
                """SELECT eid,occurred,delivered,delivered_at FROM outbox_events
                WHERE rid=:r ORDER BY occurred""",
                r=rid,
            )
            item["adjustment"] = await one(
                c, "SELECT * FROM adjustments WHERE rid=:r", r=rid
            )
            return item

    @admin.get("/diagnostics")
    async def diagnostics(
        request: Request, app: str, days: int = Query(7, ge=1, le=366)
    ) -> Row:
        team = request.state.team
        args = dict(t=team, a=app, days=days, live=profiles.live())
        async with db.bill.connect() as c:
            if not app or not await one(
                c,
                """SELECT app FROM api_keys
                WHERE app=:a AND live=:live AND (:t='' OR tenant=:t)""",
                **args,
            ):
                raise HTTPException(404, "未找到应用")
            rejected = await rows(
                c,
                """SELECT request_id,status,reason,created
                FROM inbound WHERE app=:a AND outcome='rejected'
                AND created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())
                ORDER BY created DESC LIMIT 10""",
                **args,
            )
            unassigned = (
                []
                if team
                else await rows(
                    c,
                    """SELECT request_id,status,
                reason,created FROM inbound WHERE app='' AND outcome='rejected'
                AND created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())
                ORDER BY created DESC LIMIT 5""",
                    **args,
                )
            )
            groups = await rows(
                c,
                f"""SELECT reason,count(*) AS n FROM ({BASE}) q
                WHERE state!='processing' GROUP BY reason ORDER BY n DESC""",
                **args,
            )
            slow = await rows(
                c,
                f"""SELECT rid,model,ttft,queued,reason,elapsed
                FROM ({BASE}) q WHERE cached='false' AND state!='processing'
                ORDER BY ttft DESC,elapsed DESC LIMIT 8""",
                **args,
            )
            queue = await one(
                c,
                f"""SELECT COUNT(*) AS timed,
                ROUND(AVG(queued)) AS avg_queue, MAX(queued) AS max_queue,
                SUM(queued>=250) AS waiting FROM ({BASE}) q WHERE queued IS NOT NULL
                AND state!='processing'""",
                **args,
            )
            counts = await one(
                c,
                """SELECT COUNT(*) AS arrivals,
                COALESCE(SUM(outcome='rejected'),0) AS rejected,
                COALESCE(SUM(outcome='replay'),0) AS replay FROM inbound
                WHERE app=:a AND created>=TIMESTAMPADD(DAY,1-:days,UTC_DATE())""",
                **args,
            )
        return dict(
            groups=groups,
            slow=[numbers(r) for r in slow],
            counts=numbers(counts),
            queue=numbers(queue),
            rejected=rejected,
            unassigned=unassigned,
        )
